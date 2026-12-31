"""Read-only multi-agent token usage, live session & effective tok/s engine for Backread.

Scans local transcripts across Antigravity (~/.gemini/antigravity/brain),
Claude Code (~/.claude/projects), Codex (~/.codex/sessions), and Pi (~/.pi)
strictly read-only, maintaining an incremental SQLite index in AGENT_LENS_HOME.
Zero network requests, zero credential access, zero OAuth/MITM interception.
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import re
import sqlite3
import stat
import sys
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .antigravity_status import live_activity, report_rank, running_flag

_LOG: Any = None


def _debug_log(msg: str, *args: Any) -> None:
    global _LOG
    if _LOG is None:
        import logging

        _LOG = logging.getLogger(__name__)
    _LOG.debug(msg, *args)


def resolve_agent_lens_home(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    if agent_lens_home is not None and str(agent_lens_home).strip():
        return pathlib.Path(agent_lens_home).expanduser().resolve()
    env_home = os.environ.get("AGENT_LENS_HOME", "").strip()
    if env_home:
        return pathlib.Path(env_home).expanduser().resolve()
    return (pathlib.Path.home() / ".agent-lens").resolve()


def now_scanned_at() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def ts_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts and ts > 0 else ""


def display_path(path: pathlib.Path, home_dir: pathlib.Path) -> str:
    from .schema import display_path as _schema_display_path

    return _schema_display_path(path, home_dir)


def parse_iso_timestamp(raw: str) -> Optional[float]:
    from .schema import parse_iso_timestamp as _schema_parse_iso_timestamp

    return _schema_parse_iso_timestamp(raw)


def scrub_sensitive_text(text: str) -> str:
    from .schema import scrub_sensitive_text as _schema_scrub_sensitive_text

    return _schema_scrub_sensitive_text(text)


_USAGE_LOCK = threading.Lock()
_USAGE_QUERY_CACHE_LOCK = threading.Lock()
_USAGE_QUERY_CACHE: Dict[Tuple[Any, ...], Tuple[int, Tuple[Optional[Tuple[Any, ...]], ...], Dict[str, Any]]] = {}
_MAX_USAGE_QUERY_CACHE = 64

USAGE_SCHEMA_REV = 3
HOUR_MS = 3_600_000
FIVE_HOURS_MS = 5 * 3600 * 1000
DAY_MS = 24 * 3600 * 1000
MIN_VALID_TURN_MS = 250
MAX_VALID_TURN_MS = 600_000
MIN_TPS_OUTPUT_TOKENS = 8
LIVE_RUNNING_WINDOW_SEC = 90.0
LIVE_RECENT_WINDOW_SEC = 300.0
PRICING_REL_PATH = pathlib.Path(".config") / "agent-lens" / "usage_pricing.json"

AGENT_LABELS: Dict[str, str] = {
    "antigravity": "Antigravity",
    "claude": "Claude Code",
    "codex": "Codex",
    "pi": "Pi",
}
AGENT_ORDER: Tuple[str, ...] = ("antigravity", "claude", "codex", "pi")

DEFAULT_EXCHANGE_RATES: Dict[str, float] = {
    "USD": 1.0,
    "CNY": 7.25,
    "EUR": 0.92,
    "JPY": 152.0,
}

# USD per 1,000,000 tokens: (input, output, cache_read, cache_write)
DEFAULT_MODEL_PRICING: Dict[str, Dict[str, float]] = {
    # Claude 5 / 4.5 / 4 / 3.5 families
    "claude-opus-5-5": {"input": 5.0, "output": 25.0, "cacheRead": 0.50, "cacheWrite": 6.25},
    "claude-opus-4-6": {"input": 5.0, "output": 25.0, "cacheRead": 0.50, "cacheWrite": 6.25},
    "claude-opus-4-5": {"input": 5.0, "output": 25.0, "cacheRead": 0.50, "cacheWrite": 6.25},
    "claude-opus-4-1": {"input": 15.0, "output": 75.0, "cacheRead": 1.50, "cacheWrite": 18.75},
    "claude-opus-4": {"input": 15.0, "output": 75.0, "cacheRead": 1.50, "cacheWrite": 18.75},
    "claude-sonnet-5": {"input": 3.0, "output": 15.0, "cacheRead": 0.30, "cacheWrite": 3.75},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0, "cacheRead": 0.30, "cacheWrite": 3.75},
    "claude-sonnet-4-5": {"input": 3.0, "output": 15.0, "cacheRead": 0.30, "cacheWrite": 3.75},
    "claude-sonnet-4": {"input": 3.0, "output": 15.0, "cacheRead": 0.30, "cacheWrite": 3.75},
    "claude-3-7-sonnet": {"input": 3.0, "output": 15.0, "cacheRead": 0.30, "cacheWrite": 3.75},
    "claude-3-5-sonnet": {"input": 3.0, "output": 15.0, "cacheRead": 0.30, "cacheWrite": 3.75},
    "claude-haiku-4-5": {"input": 1.0, "output": 5.0, "cacheRead": 0.10, "cacheWrite": 1.25},
    "claude-3-5-haiku": {"input": 0.80, "output": 4.0, "cacheRead": 0.08, "cacheWrite": 1.0},
    # OpenAI / Codex families
    "gpt-6.3-astra": {"input": 2.50, "output": 15.0, "cacheRead": 0.25, "cacheWrite": 0.0},
    "gpt-6": {"input": 2.50, "output": 15.0, "cacheRead": 0.25, "cacheWrite": 0.0},
    "gpt-5.4": {"input": 2.50, "output": 15.0, "cacheRead": 0.25, "cacheWrite": 0.0},
    "gpt-5.3-codex": {"input": 1.75, "output": 14.0, "cacheRead": 0.175, "cacheWrite": 0.0},
    "gpt-5.2-codex": {"input": 1.75, "output": 14.0, "cacheRead": 0.175, "cacheWrite": 0.0},
    "gpt-5.1-codex": {"input": 1.25, "output": 10.0, "cacheRead": 0.125, "cacheWrite": 0.0},
    "gpt-5": {"input": 1.25, "output": 10.0, "cacheRead": 0.125, "cacheWrite": 0.0},
    "gpt-5-mini": {"input": 0.25, "output": 2.0, "cacheRead": 0.025, "cacheWrite": 0.0},
    "gpt-5-nano": {"input": 0.05, "output": 0.40, "cacheRead": 0.005, "cacheWrite": 0.0},
    "gpt-4o": {"input": 2.50, "output": 10.0, "cacheRead": 1.25, "cacheWrite": 0.0},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60, "cacheRead": 0.075, "cacheWrite": 0.0},
    "o3": {"input": 2.0, "output": 8.0, "cacheRead": 0.50, "cacheWrite": 0.0},
    "o4-mini": {"input": 1.10, "output": 4.40, "cacheRead": 0.275, "cacheWrite": 0.0},
    # Gemini / Antigravity families
    "gemini-4-neon": {"input": 1.25, "output": 10.0, "cacheRead": 0.3125, "cacheWrite": 0.0},
    "gemini-4-carbon": {"input": 0.30, "output": 2.50, "cacheRead": 0.075, "cacheWrite": 0.0},
    "gemini-4-helium": {"input": 1.25, "output": 10.0, "cacheRead": 0.3125, "cacheWrite": 0.0},
    "gemini-4-hydrogen": {"input": 0.15, "output": 0.60, "cacheRead": 0.0375, "cacheWrite": 0.0},
    "gemini-3-pro": {"input": 2.0, "output": 12.0, "cacheRead": 0.50, "cacheWrite": 0.0},
    "gemini-3-flash": {"input": 0.50, "output": 3.0, "cacheRead": 0.125, "cacheWrite": 0.0},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.0, "cacheRead": 0.3125, "cacheWrite": 0.0},
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50, "cacheRead": 0.075, "cacheWrite": 0.0},
    "gemini-2.5-flash-lite": {"input": 0.10, "output": 0.40, "cacheRead": 0.025, "cacheWrite": 0.0},
    # DeepSeek / others
    "deepseek-reasoner": {"input": 0.55, "output": 2.19, "cacheRead": 0.14, "cacheWrite": 0.0},
    "deepseek-chat": {"input": 0.27, "output": 1.10, "cacheRead": 0.07, "cacheWrite": 0.0},
}

_FAMILY_FALLBACK_RULES: Tuple[Tuple[str, str], ...] = (
    ("claude-opus-5", "claude-opus-5-5"),
    ("claude-opus-4-6", "claude-opus-4-6"),
    ("claude-opus-4-5", "claude-opus-4-5"),
    ("claude-opus", "claude-opus-4"),
    ("claude-sonnet", "claude-sonnet-4-5"),
    ("claude-haiku", "claude-haiku-4-5"),
    ("gpt-6", "gpt-6"),
    ("gpt-5.4", "gpt-5.4"),
    ("gpt-5.3", "gpt-5.3-codex"),
    ("gpt-5.2", "gpt-5.2-codex"),
    ("gpt-5-mini", "gpt-5-mini"),
    ("gpt-5-nano", "gpt-5-nano"),
    ("gpt-5", "gpt-5"),
    ("codex", "gpt-5.3-codex"),
    ("o4-mini", "o4-mini"),
    ("o3", "o3"),
    ("gpt-4o-mini", "gpt-4o-mini"),
    ("gpt-4o", "gpt-4o"),
    ("gemini-4-neon", "gemini-4-neon"),
    ("gemini-neon", "gemini-4-neon"),
    ("gemini-4-carbon", "gemini-4-carbon"),
    ("gemini-carbon", "gemini-4-carbon"),
    ("gemini-4-helium", "gemini-4-helium"),
    ("gemini-helium", "gemini-4-helium"),
    ("gemini-4-hydrogen", "gemini-4-hydrogen"),
    ("gemini-hydrogen", "gemini-4-hydrogen"),
    ("gemini-3-pro", "gemini-3-pro"),
    ("gemini-3-flash", "gemini-3-flash"),
    ("gemini-2.5-flash-lite", "gemini-2.5-flash-lite"),
    ("gemini-2.5-flash", "gemini-2.5-flash"),
    ("gemini-2.5-pro", "gemini-2.5-pro"),
    ("gemini", "gemini-2.5-pro"),
    ("deepseek-reasoner", "deepseek-reasoner"),
    ("deepseek", "deepseek-chat"),
)

_CODEX_ROLLOUT_UUID_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")
_AG_ACTIVE_WS_RE = re.compile(r"Active Workspaces:\s*\n\s*-\s*(/[^\n\r]+)")
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_DATE_STR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MODEL_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{6}|v\d+:\d+|latest|preview|xhigh|high|medium|low)$")
_LAST_SYNC_TS: Dict[str, float] = {}
_SYNC_MIN_INTERVAL_SEC = 1.2
_HOUR_BUCKET_CACHE: Dict[int, Tuple[str, int]] = {}
_HOUR_BUCKET_TZ: Tuple[int, int] = (time.timezone, time.altzone)


def _ms_to_local_day_hour(ts_ms: int) -> Tuple[str, int]:
    global _HOUR_BUCKET_TZ
    cur_tz = (time.timezone, time.altzone)
    if cur_tz != _HOUR_BUCKET_TZ:
        _HOUR_BUCKET_CACHE.clear()
        _HOUR_BUCKET_TZ = cur_tz
    hour_key = ts_ms // 3_600_000
    hit = _HOUR_BUCKET_CACHE.get(hour_key)
    if hit is not None:
        return hit
    tm = time.localtime(hour_key * 3600)
    val = (f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}", tm.tm_hour)
    if len(_HOUR_BUCKET_CACHE) > 32768:
        _HOUR_BUCKET_CACHE.clear()
    _HOUR_BUCKET_CACHE[hour_key] = val
    return val


def _parse_ts_ms(raw: Any) -> Optional[int]:
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        return int(val if val > 1e12 else val * 1000.0)
    if isinstance(raw, str) and raw.strip():
        sec = parse_iso_timestamp(raw.strip())
        if sec is not None and sec > 0:
            return int(round(sec * 1000.0))
    return None


def _clean_title(raw: Any, max_chars: int = 84) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    m = _USER_REQ_RE.search(txt)
    if m:
        txt = m.group(1).strip()
    one = " ".join(txt.split()).strip()
    if not one or one.startswith(("<environment_context", "<permissions", "<INSTRUCTIONS", "<SYSTEM_MESSAGE")):
        return ""
    return scrub_sensitive_text(one)[:max_chars]


def _bound_turn_ms(delta_ms: int) -> int:
    if MIN_VALID_TURN_MS <= delta_ms <= MAX_VALID_TURN_MS:
        return int(delta_ms)
    return 0


def compute_effective_tps(output_tokens: int, duration_ms: int) -> Optional[float]:
    if duration_ms < MIN_VALID_TURN_MS or output_tokens < MIN_TPS_OUTPUT_TOKENS:
        return None
    tps = output_tokens / (duration_ms / 1000.0)
    if tps <= 0.0 or tps > 2000.0:
        return None
    return round(tps, 1)


def _workspace_label_from_cwd(raw_cwd: str, home_dir: pathlib.Path) -> Tuple[str, str]:
    cleaned = (raw_cwd or "").strip().rstrip("/")
    if not cleaned:
        return "unbound", "Unbound workspace"
    norm = cleaned.replace("\\", "/")
    base = pathlib.PurePosixPath(norm).name or norm
    disp = display_path(pathlib.Path(cleaned), home_dir) if cleaned.startswith("/") else cleaned
    wid = re.sub(r"[^a-zA-Z0-9._-]+", "-", base.lower()).strip("-") or "workspace"
    return wid, scrub_sensitive_text(base if len(base) >= 2 else disp)


def _pricing_config_path(home_dir: Optional[pathlib.Path] = None) -> pathlib.Path:
    home = (home_dir or pathlib.Path.home()).expanduser()
    return home / PRICING_REL_PATH


def load_pricing_config(home_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    path = _pricing_config_path(home_dir)
    currency = "USD"
    rates = dict(DEFAULT_EXCHANGE_RATES)
    custom_models: Dict[str, Dict[str, float]] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                cur = str(raw.get("currency") or "USD").strip().upper()
                if cur in DEFAULT_EXCHANGE_RATES:
                    currency = cur
                raw_fx = raw.get("exchangeRates")
                if isinstance(raw_fx, dict):
                    for k, default_v in DEFAULT_EXCHANGE_RATES.items():
                        try:
                            val = float(raw_fx.get(k, default_v))
                            if 0 < val < 100000:
                                rates[k] = round(val, 6)
                        except (TypeError, ValueError):
                            rates[k] = default_v
                    rates["USD"] = 1.0
                raw_models = raw.get("customModels")
                if isinstance(raw_models, dict):
                    for m_name, m_cfg in raw_models.items():
                        key = str(m_name or "").strip().lower()
                        if not key or not isinstance(m_cfg, dict):
                            continue
                        try:
                            custom_models[key] = {
                                "input": max(0.0, float(m_cfg.get("input", 0.0))),
                                "output": max(0.0, float(m_cfg.get("output", 0.0))),
                                "cacheRead": max(0.0, float(m_cfg.get("cacheRead", 0.0))),
                                "cacheWrite": max(0.0, float(m_cfg.get("cacheWrite", 0.0))),
                            }
                        except (TypeError, ValueError) as exc:
                            _debug_log("Ignoring malformed custom pricing for %s: %s", key, exc)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _debug_log("Could not read usage pricing config %s: %s", path, exc)
    return {
        "currency": currency,
        "exchangeRates": rates,
        "customModels": custom_models,
    }


def save_pricing_config(
    payload: Mapping[str, Any],
    *,
    home_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    path = _pricing_config_path(home_dir)
    action = str(payload.get("action") or "save").strip().lower()
    if action == "reset":
        try:
            if not path.is_symlink() and path.is_file():
                path.unlink()
        except OSError as exc:
            _debug_log("Could not delete pricing config %s: %s", path, exc)
        with _USAGE_QUERY_CACHE_LOCK:
            _USAGE_QUERY_CACHE.clear()
        return load_pricing_config(home_dir)

    current = load_pricing_config(home_dir)
    currency = current["currency"]
    if "currency" in payload:
        cand_cur = str(payload.get("currency") or "").strip().upper()
        if cand_cur in DEFAULT_EXCHANGE_RATES:
            currency = cand_cur

    rates = dict(current["exchangeRates"])
    if isinstance(payload.get("exchangeRates"), Mapping):
        for k, v in payload["exchangeRates"].items():
            ku = str(k).strip().upper()
            if ku in DEFAULT_EXCHANGE_RATES and ku != "USD":
                try:
                    fv = float(v)
                    if math.isfinite(fv) and 0.0001 <= fv <= 100000.0:
                        rates[ku] = round(fv, 6)
                except (TypeError, ValueError) as exc:
                    _debug_log("Ignoring invalid FX rate for %s: %s", ku, exc)
    rates["USD"] = 1.0

    custom_models = dict(current["customModels"])
    if isinstance(payload.get("customModels"), Mapping):
        for m_name, m_cfg in payload["customModels"].items():
            key = str(m_name or "").strip().lower()
            if not key or len(key) > 120:
                continue
            if m_cfg is None:
                custom_models.pop(key, None)
                continue
            if not isinstance(m_cfg, Mapping):
                continue
            try:
                vals = [
                    float(m_cfg.get("input", 0.0)),
                    float(m_cfg.get("output", 0.0)),
                    float(m_cfg.get("cacheRead", 0.0)),
                    float(m_cfg.get("cacheWrite", 0.0)),
                ]
                if not all(math.isfinite(x) for x in vals):
                    continue
                custom_models[key] = {
                    "input": round(max(0.0, min(10000.0, vals[0])), 6),
                    "output": round(max(0.0, min(10000.0, vals[1])), 6),
                    "cacheRead": round(max(0.0, min(10000.0, vals[2])), 6),
                    "cacheWrite": round(max(0.0, min(10000.0, vals[3])), 6),
                }
            except (TypeError, ValueError) as exc:
                _debug_log("Ignoring invalid model pricing for %s: %s", key, exc)

    out = {
        "currency": currency,
        "exchangeRates": rates,
        "customModels": custom_models,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError(f"Refusing to overwrite symlinked pricing config: {path}")
    import tempfile

    fd, tmp_name = tempfile.mkstemp(prefix=".usage-pricing-", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(out, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            _debug_log("Cleanup failed for temp pricing file %s: %s", tmp_name, exc)
        raise
    with _USAGE_QUERY_CACHE_LOCK:
        _USAGE_QUERY_CACHE.clear()
    return out


def resolve_model_pricing(
    model: str,
    custom_models: Mapping[str, Mapping[str, float]],
) -> Tuple[Dict[str, float], str]:
    raw = (model or "").strip().lower()
    if "/" in raw:
        raw = raw.rsplit("/", 1)[-1]
    if not raw:
        return {"input": 0.0, "output": 0.0, "cacheRead": 0.0, "cacheWrite": 0.0}, "unknown"
    if raw in custom_models:
        return dict(custom_models[raw]), "custom"
    stripped = _MODEL_DATE_SUFFIX_RE.sub("", raw)
    if stripped in custom_models:
        return dict(custom_models[stripped]), "custom"
    if raw in DEFAULT_MODEL_PRICING:
        return dict(DEFAULT_MODEL_PRICING[raw]), "exact"
    if stripped in DEFAULT_MODEL_PRICING:
        return dict(DEFAULT_MODEL_PRICING[stripped]), "exact"
    for pfx, target in _FAMILY_FALLBACK_RULES:
        if raw.startswith(pfx) or stripped.startswith(pfx) or pfx in raw:
            return dict(DEFAULT_MODEL_PRICING[target]), "family"
    return {"input": 0.0, "output": 0.0, "cacheRead": 0.0, "cacheWrite": 0.0}, "unknown"


def compute_cost_usd(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    rates: Mapping[str, float],
    provider_cost_usd: Optional[float] = None,
) -> float:
    if provider_cost_usd is not None and provider_cost_usd > 0.0:
        return float(provider_cost_usd)
    return (
        (input_tokens * float(rates.get("input", 0.0)))
        + (output_tokens * float(rates.get("output", 0.0)))
        + (cache_read_tokens * float(rates.get("cacheRead", 0.0)))
        + (cache_write_tokens * float(rates.get("cacheWrite", 0.0)))
    ) / 1_000_000.0


def compute_cache_hit_rate(input_tokens: int, cache_write_tokens: int, cache_read_tokens: int) -> float:
    denom = input_tokens + cache_write_tokens + cache_read_tokens
    if denom <= 0:
        return 0.0
    return round((cache_read_tokens / denom) * 100.0, 2)


_USAGE_EVENTS_SECONDARY_INDEXES: Tuple[Tuple[str, str], ...] = (
    ("idx_usage_events_ts_desc", "CREATE INDEX IF NOT EXISTS idx_usage_events_ts_desc ON usage_events(ts_ms DESC, id DESC)"),
    ("idx_usage_events_filter", "CREATE INDEX IF NOT EXISTS idx_usage_events_filter ON usage_events(agent, model, workspace_id, ts_ms DESC)"),
    ("idx_usage_events_agent_ts", "CREATE INDEX IF NOT EXISTS idx_usage_events_agent_ts ON usage_events(agent, ts_ms)"),
    ("idx_usage_events_session", "CREATE INDEX IF NOT EXISTS idx_usage_events_session ON usage_events(session_id, ts_ms)"),
)

_REV3_DDL_STATEMENTS: Tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_usage_events_ts_desc ON usage_events(ts_ms DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_filter ON usage_events(agent, model, workspace_id, ts_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_scanned_files_mtime ON scanned_files(mtime_ns DESC)",
    """
    CREATE TABLE IF NOT EXISTS usage_hour_rollups (
        hour_epoch INTEGER NOT NULL,
        agent TEXT NOT NULL,
        model TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        workspace_label TEXT NOT NULL,
        req_cnt INTEGER NOT NULL,
        in_tok INTEGER NOT NULL,
        out_tok INTEGER NOT NULL,
        cr_tok INTEGER NOT NULL,
        cw_tok INTEGER NOT NULL,
        reas_tok INTEGER NOT NULL,
        timed_out_tok INTEGER NOT NULL,
        timed_ms INTEGER NOT NULL,
        timed_cnt INTEGER NOT NULL,
        prov_cost_usd REAL NOT NULL,
        priced_in_tok INTEGER NOT NULL,
        priced_out_tok INTEGER NOT NULL,
        priced_cr_tok INTEGER NOT NULL,
        priced_cw_tok INTEGER NOT NULL,
        PRIMARY KEY (hour_epoch, agent, model, workspace_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_uhr_epoch ON usage_hour_rollups(hour_epoch)",
    """
    CREATE TABLE IF NOT EXISTS usage_hour_sessions (
        hour_epoch INTEGER NOT NULL,
        agent TEXT NOT NULL,
        model TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        PRIMARY KEY (hour_epoch, agent, model, workspace_id, session_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_file_rollups (
        file_path TEXT NOT NULL,
        model TEXT NOT NULL,
        req_cnt INTEGER NOT NULL,
        in_tok INTEGER NOT NULL,
        out_tok INTEGER NOT NULL,
        cr_tok INTEGER NOT NULL,
        cw_tok INTEGER NOT NULL,
        prov_cost_usd REAL NOT NULL,
        priced_in_tok INTEGER NOT NULL,
        priced_out_tok INTEGER NOT NULL,
        priced_cr_tok INTEGER NOT NULL,
        priced_cw_tok INTEGER NOT NULL,
        PRIMARY KEY (file_path, model)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ag_summaries_cache (
        conversation_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        workspace_label TEXT NOT NULL,
        status_raw TEXT NOT NULL,
        is_turn_running INTEGER NOT NULL,
        is_not_fully_idle INTEGER NOT NULL,
        killed INTEGER NOT NULL,
        last_modified_ms INTEGER NOT NULL,
        parent_id TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ag_sum_active ON ag_summaries_cache(killed, is_turn_running, is_not_fully_idle, last_modified_ms DESC)",
)

_ROLLUP_SELECT_COLS = """
    ts_ms / 3600000 AS hour_epoch,
    agent,
    model,
    workspace_id,
    MAX(workspace_label),
    COUNT(*),
    SUM(input_tokens),
    SUM(output_tokens),
    SUM(cache_read_tokens),
    SUM(cache_write_tokens),
    SUM(reasoning_tokens),
    SUM(CASE WHEN duration_ms >= 250 AND output_tokens >= 8 THEN output_tokens ELSE 0 END),
    SUM(CASE WHEN duration_ms >= 250 AND output_tokens >= 8 THEN duration_ms ELSE 0 END),
    SUM(CASE WHEN duration_ms >= 250 AND output_tokens >= 8 THEN 1 ELSE 0 END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN provider_cost_usd ELSE 0.0 END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE input_tokens END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE output_tokens END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE cache_read_tokens END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE cache_write_tokens END)
"""

_FILE_ROLLUP_SELECT_COLS = """
    file_path,
    model,
    COUNT(*),
    SUM(input_tokens),
    SUM(output_tokens),
    SUM(cache_read_tokens),
    SUM(cache_write_tokens),
    SUM(CASE WHEN provider_cost_usd > 0 THEN provider_cost_usd ELSE 0.0 END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE input_tokens END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE output_tokens END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE cache_read_tokens END),
    SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE cache_write_tokens END)
"""


def _refresh_codex_quota_meta_in_tx(conn: sqlite3.Connection) -> None:
    q_rows = conn.execute(
        "SELECT rate_limit_json FROM scanned_files WHERE agent = 'codex' AND rate_limit_json != ''"
    ).fetchall()
    best_obs = -1
    best_raw = ""
    for (raw_j,) in q_rows:
        try:
            p = json.loads(str(raw_j))
        except (ValueError, json.JSONDecodeError):
            continue
        if isinstance(p, dict):
            obs = int(p.get("observedAtMs") or 0)
            if obs > best_obs:
                best_obs = obs
                best_raw = str(raw_j)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('codex_latest_quota_json', ?)",
        (best_raw,),
    )


def _refresh_rollup_filter_meta_in_tx(conn: sqlite3.Connection) -> None:
    all_models = [
        str(r[0])
        for r in conn.execute("SELECT DISTINCT model FROM usage_hour_rollups ORDER BY model").fetchall()
    ]
    all_workspaces = [
        {"id": str(r[0]), "label": str(r[1])}
        for r in conn.execute(
            "SELECT workspace_id, MAX(workspace_label) FROM usage_hour_rollups GROUP BY workspace_id ORDER BY MAX(workspace_label)"
        ).fetchall()
    ]
    total_events_db = int(
        conn.execute("SELECT COALESCE(SUM(req_cnt), 0) FROM usage_hour_rollups").fetchone()[0]
    )
    total_files_db = int(conn.execute("SELECT COUNT(*) FROM scanned_files").fetchone()[0])
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('rollup_filter_meta_v1', ?)",
        (
            json.dumps(
                {
                    "models": all_models,
                    "workspaces": all_workspaces,
                    "totalEvents": total_events_db,
                    "totalFiles": total_files_db,
                },
                separators=(",", ":"),
                ensure_ascii=False,
            ),
        ),
    )


def _load_rollup_filter_meta(
    conn: sqlite3.Connection,
) -> Tuple[List[str], List[Dict[str, str]], int, int]:
    row = conn.execute("SELECT value FROM meta WHERE key = 'rollup_filter_meta_v1'").fetchone()
    if row is not None:
        try:
            parsed = json.loads(str(row[0]))
            if (
                isinstance(parsed, dict)
                and isinstance(parsed.get("models"), list)
                and isinstance(parsed.get("workspaces"), list)
            ):
                return (
                    parsed["models"],
                    parsed["workspaces"],
                    int(parsed.get("totalEvents") or 0),
                    int(parsed.get("totalFiles") or 0),
                )
        except (ValueError, json.JSONDecodeError) as exc:
            _debug_log("rollup_filter_meta_v1 decode fallback: %s", exc)
    all_models = [
        str(r[0])
        for r in conn.execute("SELECT DISTINCT model FROM usage_hour_rollups ORDER BY model").fetchall()
    ]
    all_workspaces = [
        {"id": str(r[0]), "label": str(r[1])}
        for r in conn.execute(
            "SELECT workspace_id, MAX(workspace_label) FROM usage_hour_rollups GROUP BY workspace_id ORDER BY MAX(workspace_label)"
        ).fetchall()
    ]
    total_events_db = int(
        conn.execute("SELECT COALESCE(SUM(req_cnt), 0) FROM usage_hour_rollups").fetchone()[0]
    )
    total_files_db = int(conn.execute("SELECT COUNT(*) FROM scanned_files").fetchone()[0])
    return all_models, all_workspaces, total_events_db, total_files_db


def _backfill_all_rollups_in_tx(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM usage_hour_rollups")
    conn.execute("DELETE FROM usage_hour_sessions")
    conn.execute("DELETE FROM usage_file_rollups")
    conn.execute(
        f"""
        INSERT INTO usage_hour_rollups (
            hour_epoch, agent, model, workspace_id, workspace_label,
            req_cnt, in_tok, out_tok, cr_tok, cw_tok, reas_tok,
            timed_out_tok, timed_ms, timed_cnt,
            prov_cost_usd, priced_in_tok, priced_out_tok, priced_cr_tok, priced_cw_tok
        )
        SELECT {_ROLLUP_SELECT_COLS}
        FROM usage_events
        GROUP BY 1, 2, 3, 4
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO usage_hour_sessions (
            hour_epoch, agent, model, workspace_id, session_id
        )
        SELECT ts_ms / 3600000, agent, model, workspace_id, session_id
        FROM usage_events
        """
    )
    conn.execute(
        f"""
        INSERT INTO usage_file_rollups (
            file_path, model, req_cnt, in_tok, out_tok, cr_tok, cw_tok,
            prov_cost_usd, priced_in_tok, priced_out_tok, priced_cr_tok, priced_cw_tok
        )
        SELECT {_FILE_ROLLUP_SELECT_COLS}
        FROM usage_events
        GROUP BY 1, 2
        """
    )
    _refresh_codex_quota_meta_in_tx(conn)
    _refresh_rollup_filter_meta_in_tx(conn)


def _refresh_hour_rollups_in_tx(conn: sqlite3.Connection, affected_hours: Set[int]) -> None:
    if not affected_hours:
        return
    hours_sorted = sorted(affected_hours)
    # Delete affected hours in chunks well below SQLite's variable limit
    for i in range(0, len(hours_sorted), 400):
        chunk = hours_sorted[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        conn.execute(f"DELETE FROM usage_hour_rollups WHERE hour_epoch IN ({ph})", chunk)
        conn.execute(f"DELETE FROM usage_hour_sessions WHERE hour_epoch IN ({ph})", chunk)

    # Collapse sorted hours into contiguous [h_start, h_end] runs so SQLite uses idx_usage_events_ts
    runs: List[Tuple[int, int]] = []
    r_start = hours_sorted[0]
    r_prev = r_start
    for h in hours_sorted[1:]:
        if h == r_prev + 1:
            r_prev = h
        else:
            runs.append((r_start, r_prev))
            r_start = r_prev = h
    runs.append((r_start, r_prev))

    # Re-aggregate per contiguous run (or small OR batches) via ts_ms range index
    for i in range(0, len(runs), 16):
        batch = runs[i : i + 16]
        or_clauses: List[str] = []
        params: List[int] = []
        for h0, h1 in batch:
            or_clauses.append("(ts_ms >= ? AND ts_ms < ?)")
            params.append(h0 * HOUR_MS)
            params.append((h1 + 1) * HOUR_MS)
        where_expr = " OR ".join(or_clauses)
        conn.execute(
            f"""
            INSERT INTO usage_hour_rollups (
                hour_epoch, agent, model, workspace_id, workspace_label,
                req_cnt, in_tok, out_tok, cr_tok, cw_tok, reas_tok,
                timed_out_tok, timed_ms, timed_cnt,
                prov_cost_usd, priced_in_tok, priced_out_tok, priced_cr_tok, priced_cw_tok
            )
            SELECT {_ROLLUP_SELECT_COLS}
            FROM usage_events
            WHERE {where_expr}
            GROUP BY 1, 2, 3, 4
            """,
            params,
        )
        conn.execute(
            f"""
            INSERT OR IGNORE INTO usage_hour_sessions (
                hour_epoch, agent, model, workspace_id, session_id
            )
            SELECT ts_ms / 3600000, agent, model, workspace_id, session_id
            FROM usage_events
            WHERE {where_expr}
            """,
            params,
        )


def _refresh_file_rollups_in_tx(conn: sqlite3.Connection, dirty_fkeys: Sequence[str]) -> None:
    if not dirty_fkeys:
        return
    uniq = list(dict.fromkeys(dirty_fkeys))
    for i in range(0, len(uniq), 400):
        chunk = uniq[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        conn.execute(f"DELETE FROM usage_file_rollups WHERE file_path IN ({ph})", chunk)
    for fk in uniq:
        conn.execute(
            f"""
            INSERT INTO usage_file_rollups (
                file_path, model, req_cnt, in_tok, out_tok, cr_tok, cw_tok,
                prov_cost_usd, priced_in_tok, priced_out_tok, priced_cr_tok, priced_cw_tok
            )
            SELECT {_FILE_ROLLUP_SELECT_COLS}
            FROM usage_events
            WHERE file_path = ?
            GROUP BY 1, 2
            """,
            (fk,),
        )


def _open_cache_db(agent_lens_home: Optional[pathlib.Path] = None) -> sqlite3.Connection:
    root = resolve_agent_lens_home(agent_lens_home)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "usage_cache_v1.sqlite"
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA mmap_size=134217728;")

    cur_rev: Optional[str] = None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_rev'").fetchone()
        if row is not None:
            cur_rev = str(row[0])
    except sqlite3.OperationalError:
        cur_rev = None

    if cur_rev == str(USAGE_SCHEMA_REV):
        return conn

    # Creating or migrating: ensure persistent WAL mode and run atomically inside BEGIN IMMEDIATE
    conn.execute("PRAGMA journal_mode=WAL;")
    prev_iso = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Re-check rev inside write lock in case another process just migrated
        try:
            row2 = conn.execute("SELECT value FROM meta WHERE key = 'schema_rev'").fetchone()
            cur_rev = str(row2[0]) if row2 is not None else None
        except sqlite3.OperationalError:
            cur_rev = None

        if cur_rev == str(USAGE_SCHEMA_REV):
            conn.execute("COMMIT")
            return conn

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        can_migrate_v2 = (
            cur_rev == "2"
            and "scanned_files" in tables
            and "usage_events" in tables
        )

        if can_migrate_v2:
            # In-place Rev 2 -> 3 migration: preserve scanned_files & usage_events (zero 2.8 GB rescan!)
            for stmt in _REV3_DDL_STATEMENTS:
                conn.execute(stmt)
            _backfill_all_rollups_in_tx(conn)
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_rev', ?)",
                (str(USAGE_SCHEMA_REV),),
            )
            conn.execute("COMMIT")
            return conn

        # Fresh DB or pre-Rev-2 DB: clean rebuild with full Rev 3 schema
        for tbl in (
            "ag_summaries_cache",
            "usage_hour_rollups",
            "usage_hour_sessions",
            "usage_file_rollups",
            "scanned_files",
            "usage_events",
            "meta",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scanned_files (
                file_path TEXT PRIMARY KEY,
                agent TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL,
                last_offset INTEGER NOT NULL DEFAULT 0,
                session_id TEXT NOT NULL DEFAULT '',
                workspace_id TEXT NOT NULL DEFAULT 'unbound',
                workspace_label TEXT NOT NULL DEFAULT 'Unbound workspace',
                last_model TEXT NOT NULL DEFAULT '',
                session_title TEXT NOT NULL DEFAULT '',
                last_event_ts_ms INTEGER NOT NULL DEFAULT 0,
                last_phase TEXT NOT NULL DEFAULT 'idle',
                is_running_hint INTEGER NOT NULL DEFAULT 0,
                turn_anchor_ms INTEGER NOT NULL DEFAULT 0,
                pending_dedup_key TEXT NOT NULL DEFAULT '',
                pending_start_ms INTEGER NOT NULL DEFAULT 0,
                prev_tot_in INTEGER NOT NULL DEFAULT 0,
                prev_tot_cr INTEGER NOT NULL DEFAULT 0,
                prev_tot_cw INTEGER NOT NULL DEFAULT 0,
                prev_tot_out INTEGER NOT NULL DEFAULT 0,
                prev_tot_reas INTEGER NOT NULL DEFAULT 0,
                prev_tot_all INTEGER NOT NULL DEFAULT 0,
                rate_limit_json TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT NOT NULL,
                dedup_key TEXT NOT NULL,
                ts_ms INTEGER NOT NULL,
                agent TEXT NOT NULL,
                model TEXT NOT NULL,
                session_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                workspace_label TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                provider TEXT NOT NULL DEFAULT '',
                source_kind TEXT NOT NULL DEFAULT '',
                provider_cost_usd REAL,
                UNIQUE(file_path, dedup_key)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_events_agent_ts ON usage_events(agent, ts_ms)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_events_session ON usage_events(session_id, ts_ms)")
        for stmt in _REV3_DDL_STATEMENTS:
            conn.execute(stmt)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_rev', ?)",
            (str(USAGE_SCHEMA_REV),),
        )
        conn.execute("COMMIT")
        return conn
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error as rb_exc:
            _debug_log("Rollback skipped after usage DB open error: %s", rb_exc)
        conn.close()
        raise
    finally:
        try:
            conn.isolation_level = prev_iso
        except sqlite3.Error as iso_exc:
            _debug_log("Ignored isolation_level restore error on usage DB: %s", iso_exc)


_PI_SKIP_DIRS = frozenset({"node_modules", ".git", "npm", "agent-browser", "web-search-cache", "bin"})


def _scandir_jsonl(root: pathlib.Path, *, skip_dirs: frozenset[str] = frozenset()) -> List[pathlib.Path]:
    root_str = str(root)
    if not os.path.isdir(root_str):
        return []
    out: List[pathlib.Path] = []
    stack = [root_str]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not skip_dirs or entry.name not in skip_dirs:
                                stack.append(entry.path)
                        elif entry.name.endswith(".jsonl") and (
                            entry.is_file(follow_symlinks=False)
                            or (entry.is_symlink() and entry.is_file(follow_symlinks=True))
                        ):
                            out.append(pathlib.Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def _sqlite_db_stat_sig(db_path: pathlib.Path) -> Optional[Tuple[Any, ...]]:
    try:
        real = os.path.realpath(str(db_path))
        st = os.stat(real)
    except OSError:
        return None
    wal_sig: Optional[Tuple[int, int, int]] = None
    try:
        wst = os.stat(real + "-wal")
        wal_sig = (int(wst.st_ino), int(wst.st_mtime_ns), int(wst.st_size))
    except OSError:
        wal_sig = None
    return (real, int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), wal_sig)


def _usage_index_sig(db_path: pathlib.Path) -> Optional[Tuple[Any, ...]]:
    signature = _sqlite_db_stat_sig(db_path)
    # Opening a WAL-mode database can transiently create a zero-length WAL.
    # It has no committed frames. A non-empty WAL is always part of the key.
    if signature and signature[-1] is not None and signature[-1][-1] == 0:
        return (*signature[:-1], None)
    return signature


def _optional_file_stat_sig(path: pathlib.Path) -> Optional[Tuple[str, int, int, int, int]]:
    try:
        real = os.path.realpath(str(path))
        st = os.stat(real)
        return (real, int(st.st_ino), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size))
    except OSError:
        return None


def _ag_summaries_stat_sigs(home_dir: pathlib.Path) -> Tuple[Optional[Tuple[Any, ...]], ...]:
    return tuple(
        _sqlite_db_stat_sig(home_dir / ".gemini" / sub / "conversation_summaries.db")
        for sub in ("antigravity", "antigravity-cli", "antigravity-ide")
    )


def _load_native_usage_scanner(force_import: bool = True):
    mod = sys.modules.get("lens_data._native")
    if mod is not None:
        return getattr(mod, "scan_usage_files", None)
    if not force_import:
        return None
    try:
        from ._native import scan_usage_files
        return scan_usage_files
    except ImportError:
        return None


def _discover_agent_log_files_with_stat(
    home_dir: pathlib.Path,
    *,
    collect_watched_dirs: bool = False,
) -> Tuple[List[Tuple[str, str, str, int, int]], List[Tuple[str, int]]]:
    """Fast single-pass read-only discovery returning (files, watched_dirs).

    Each file tuple is `(agent, raw_path, real_fkey, mtime_ns, size_bytes)`.
    Each watched_dir tuple is `(path_str, mtime_ns)` where `-1` means expected missing.
    """
    found: List[Tuple[str, str, str, int, int]] = []
    watched_dirs: List[Tuple[str, int]] = []
    watched_seen: Set[str] = set()
    home_str = str(home_dir)

    def _record_dir(path_str: str, mtime_ns: int) -> None:
        if collect_watched_dirs and path_str not in watched_seen:
            watched_seen.add(path_str)
            watched_dirs.append((path_str, mtime_ns))

    for agent, rel_parts, skip_dirs in (
        ("claude", (".claude", "projects"), frozenset()),
        ("codex", (".codex", "sessions"), frozenset()),
        ("pi", (".pi",), _PI_SKIP_DIRS),
    ):
        root_str = os.path.join(home_str, *rel_parts)
        try:
            rst = os.stat(root_str)
            if not stat.S_ISDIR(rst.st_mode):
                _record_dir(root_str, -1)
                continue
        except OSError:
            _record_dir(root_str, -1)
            continue
        _record_dir(root_str, int(rst.st_mtime_ns))
        root_real = os.path.realpath(root_str)
        if root_real != root_str:
            _record_dir(root_real, int(rst.st_mtime_ns))
        stack = [root_real]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if not skip_dirs or entry.name not in skip_dirs:
                                    if collect_watched_dirs:
                                        dst = entry.stat(follow_symlinks=False)
                                        _record_dir(entry.path, int(dst.st_mtime_ns))
                                    stack.append(entry.path)
                            elif entry.name.endswith(".jsonl"):
                                if entry.is_symlink():
                                    if entry.is_file(follow_symlinks=True):
                                        rp = os.path.realpath(entry.path)
                                        st = os.stat(rp)
                                        found.append((agent, entry.path, rp, int(st.st_mtime_ns), int(st.st_size)))
                                elif entry.is_file(follow_symlinks=False):
                                    st = entry.stat(follow_symlinks=False)
                                    found.append((agent, entry.path, entry.path, int(st.st_mtime_ns), int(st.st_size)))
                        except OSError:
                            continue
            except OSError:
                continue

    ag_root_str = os.path.join(home_str, ".gemini", "antigravity", "brain")
    ag_ok = False
    try:
        ag_st = os.stat(ag_root_str)
        if stat.S_ISDIR(ag_st.st_mode):
            ag_ok = True
            _record_dir(ag_root_str, int(ag_st.st_mtime_ns))
        else:
            _record_dir(ag_root_str, -1)
    except OSError:
        _record_dir(ag_root_str, -1)

    if ag_ok:
        ag_real = os.path.realpath(ag_root_str)
        if ag_real != ag_root_str:
            _record_dir(ag_real, int(ag_st.st_mtime_ns))
        try:
            with os.scandir(ag_real) as it:
                for entry in it:
                    try:
                        is_link = entry.is_symlink()
                        if not is_link and not entry.is_dir(follow_symlinks=False):
                            continue
                        if is_link and not entry.is_dir(follow_symlinks=True):
                            continue
                        base = os.path.realpath(entry.path) if is_link else entry.path
                        cand = os.path.join(base, ".system_generated", "logs", "transcript.jsonl")
                        try:
                            st = os.lstat(cand)
                        except OSError:
                            _record_dir(cand, -1)
                            continue
                        if stat.S_ISLNK(st.st_mode):
                            rp = os.path.realpath(cand)
                            st = os.stat(rp)
                            if stat.S_ISREG(st.st_mode):
                                found.append(("antigravity", cand, rp, int(st.st_mtime_ns), int(st.st_size)))
                            else:
                                _record_dir(cand, -1)
                        elif stat.S_ISREG(st.st_mode):
                            found.append(("antigravity", cand, cand, int(st.st_mtime_ns), int(st.st_size)))
                        else:
                            _record_dir(cand, -1)
                    except OSError:
                        continue
        except OSError as exc:
            _debug_log("Antigravity log discovery error: %s", exc)

    return found, watched_dirs


def _discover_agent_log_files(home_dir: pathlib.Path) -> List[Tuple[str, pathlib.Path]]:
    files, _ = _discover_agent_log_files_with_stat(home_dir, collect_watched_dirs=False)
    return [(agent, pathlib.Path(raw_p)) for agent, raw_p, _, _, _ in files]


def _extract_claude_text(msg: Mapping[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return _clean_title(content)
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                cand = _clean_title(blk.get("text"))
                if cand:
                    return cand
    return ""


def _parse_claude_chunk(
    file_path: pathlib.Path,
    file_key: str,
    home_dir: pathlib.Path,
    start_offset: int,
    state: Dict[str, Any],
) -> Tuple[List[Tuple[Any, ...]], List[Tuple[int, str, str]], int, Dict[str, Any]]:
    rows_by_key: Dict[str, Tuple[Any, ...]] = {}
    session_id = state.get("session_id") or f"claude:{file_path.stem}"
    ws_id = state.get("workspace_id") or "unbound"
    ws_label = state.get("workspace_label") or "Unbound workspace"
    last_model = state.get("last_model") or ""
    session_title = state.get("session_title") or ""
    last_event_ts_ms = int(state.get("last_event_ts_ms") or 0)
    last_phase = str(state.get("last_phase") or "idle")
    is_running_hint = int(state.get("is_running_hint") or 0)
    turn_anchor_ms = int(state.get("turn_anchor_ms") or 0)
    end_offset = start_offset

    file_mtime_ms: Optional[int] = None
    try:
        with file_path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                line_start = end_offset
                end_offset += len(raw)
                has_usage = b'"usage"' in raw
                has_anchor = (
                    b'"api-request"' in raw
                    or b'"type":"user"' in raw
                    or b'"type": "user"' in raw
                    or b'"stop_reason"' in raw
                )
                need_cwd = (ws_id == "unbound") and (b'"cwd"' in raw)
                if not has_usage and not has_anchor and not need_cwd:
                    continue
                try:
                    obj = json.loads(raw)
                except UnicodeDecodeError:
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="ignore"))
                    except (ValueError, json.JSONDecodeError):
                        continue
                except (ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                if ws_id == "unbound" and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                    ws_id, ws_label = _workspace_label_from_cwd(obj["cwd"], home_dir)
                if isinstance(obj.get("sessionId"), str) and obj["sessionId"].strip():
                    session_id = f"claude:{obj['sessionId'].strip()}"
                ts_ms = _parse_ts_ms(obj.get("timestamp"))
                if ts_ms:
                    last_event_ts_ms = max(last_event_ts_ms, ts_ms)
                etype = str(obj.get("type") or "")
                if etype == "api-request":
                    if ts_ms:
                        turn_anchor_ms = ts_ms
                    last_phase = "responding"
                    is_running_hint = 1
                    continue
                if etype == "user":
                    if ts_ms:
                        turn_anchor_ms = ts_ms
                    if not session_title and isinstance(obj.get("message"), dict):
                        session_title = _extract_claude_text(obj["message"])
                    last_phase = "tool_use"
                    is_running_hint = 1
                    continue
                if not has_usage:
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                stop_reason = str(msg.get("stop_reason") or "").strip().lower()
                if stop_reason == "tool_use":
                    last_phase = "tool_use"
                    is_running_hint = 1
                elif stop_reason in ("end_turn", "stop_sequence", "max_tokens"):
                    last_phase = "idle"
                    is_running_hint = 0
                else:
                    last_phase = "responding"
                    is_running_hint = 1
                u = msg.get("usage")
                if not isinstance(u, dict):
                    continue
                in_tok = max(0, int(u.get("input_tokens") or 0))
                out_tok = max(0, int(u.get("output_tokens") or 0))
                cr_tok = max(0, int(u.get("cache_read_input_tokens") or 0))
                cw_tok = max(0, int(u.get("cache_creation_input_tokens") or 0))
                out_details = u.get("output_tokens_details")
                reas_tok = max(0, int(out_details.get("thinking_tokens") or 0)) if isinstance(out_details, dict) else 0
                if (in_tok + out_tok + cr_tok + cw_tok) <= 0:
                    continue
                model = str(msg.get("model") or obj.get("requestedModel") or last_model or "claude-unknown").strip()
                if model.startswith("<") or model == "synthetic":
                    continue
                last_model = model
                if ts_ms:
                    eff_ts = ts_ms
                else:
                    if file_mtime_ms is None:
                        file_mtime_ms = int(file_path.stat().st_mtime * 1000)
                    eff_ts = file_mtime_ms
                dur_ms = _bound_turn_ms(eff_ts - turn_anchor_ms) if turn_anchor_ms > 0 else 0
                mid = str(msg.get("id") or "").strip()
                rid = str(obj.get("requestId") or obj.get("requestRef") or "").strip()
                dedup_key = f"{mid}:{rid}" if (mid or rid) else f"line:{line_start}"
                prev = rows_by_key.get(dedup_key)
                if prev is not None:
                    in_tok = max(in_tok, int(prev[8]))
                    out_tok = max(out_tok, int(prev[9]))
                    cr_tok = max(cr_tok, int(prev[10]))
                    cw_tok = max(cw_tok, int(prev[11]))
                    reas_tok = max(reas_tok, int(prev[12]))
                    dur_ms = max(dur_ms, int(prev[13]))
                rows_by_key[dedup_key] = (
                    file_key,
                    dedup_key,
                    eff_ts,
                    "claude",
                    model,
                    session_id,
                    ws_id,
                    ws_label,
                    in_tok,
                    out_tok,
                    cr_tok,
                    cw_tok,
                    reas_tok,
                    dur_ms,
                    "anthropic",
                    "sidechain" if obj.get("isSidechain") else "assistant",
                    None,
                )
    except OSError as exc:
        _debug_log("Claude file parse error %s: %s", file_path, exc)

    next_state = dict(state)
    next_state.update(
        {
            "session_id": session_id,
            "workspace_id": ws_id,
            "workspace_label": ws_label,
            "last_model": last_model,
            "session_title": session_title,
            "last_event_ts_ms": last_event_ts_ms,
            "last_phase": last_phase,
            "is_running_hint": is_running_hint,
            "turn_anchor_ms": turn_anchor_ms,
        }
    )
    return list(rows_by_key.values()), [], end_offset, next_state


def _parse_codex_chunk(
    file_path: pathlib.Path,
    file_key: str,
    home_dir: pathlib.Path,
    start_offset: int,
    state: Dict[str, Any],
) -> Tuple[List[Tuple[Any, ...]], List[Tuple[int, str, str]], int, Dict[str, Any]]:
    events: List[Tuple[Any, ...]] = []
    m_stem = _CODEX_ROLLOUT_UUID_RE.match(file_path.stem)
    default_sid = f"codex:{m_stem.group(1) if m_stem else file_path.stem}"
    session_id = state.get("session_id") or default_sid
    ws_id = state.get("workspace_id") or "unbound"
    ws_label = state.get("workspace_label") or "Unbound workspace"
    last_model = state.get("last_model") or "gpt-5.3-codex"
    session_title = state.get("session_title") or ""
    last_event_ts_ms = int(state.get("last_event_ts_ms") or 0)
    last_phase = str(state.get("last_phase") or "idle")
    is_running_hint = int(state.get("is_running_hint") or 0)
    turn_anchor_ms = int(state.get("turn_anchor_ms") or 0)
    prev_in = int(state.get("prev_tot_in") or 0)
    prev_cr = int(state.get("prev_tot_cr") or 0)
    prev_cw = int(state.get("prev_tot_cw") or 0)
    prev_out = int(state.get("prev_tot_out") or 0)
    prev_reas = int(state.get("prev_tot_reas") or 0)
    prev_all = int(state.get("prev_tot_all") or 0)
    rate_limit_json = str(state.get("rate_limit_json") or "")
    end_offset = start_offset

    file_mtime_ms: Optional[int] = None
    try:
        with file_path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                line_start = end_offset
                end_offset += len(raw)
                if (
                    b'"token_count"' not in raw
                    and b'"turn_context"' not in raw
                    and b'"session_meta"' not in raw
                    and b'"task_complete"' not in raw
                    and b'"turn_aborted"' not in raw
                    and b'"reasoning"' not in raw
                    and b'"custom_tool_call' not in raw
                    and b'"function_call' not in raw
                    and b'"user_message"' not in raw
                ):
                    continue
                try:
                    obj = json.loads(raw)
                except UnicodeDecodeError:
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="ignore"))
                    except (ValueError, json.JSONDecodeError):
                        continue
                except (ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                etype = str(obj.get("type") or "")
                pl = obj.get("payload")
                if not isinstance(pl, dict):
                    continue
                ts_ms = _parse_ts_ms(obj.get("timestamp"))
                if ts_ms:
                    last_event_ts_ms = max(last_event_ts_ms, ts_ms)

                if etype == "session_meta":
                    if isinstance(pl.get("id"), str) and pl["id"].strip():
                        session_id = f"codex:{pl['id'].strip()}"
                    if isinstance(pl.get("cwd"), str) and pl["cwd"].strip():
                        ws_id, ws_label = _workspace_label_from_cwd(pl["cwd"], home_dir)
                    if isinstance(pl.get("model"), str) and pl["model"].strip():
                        last_model = pl["model"].strip()
                    continue
                if etype == "turn_context":
                    if isinstance(pl.get("model"), str) and pl["model"].strip():
                        last_model = pl["model"].strip()
                    if ws_id == "unbound" and isinstance(pl.get("cwd"), str) and pl["cwd"].strip():
                        ws_id, ws_label = _workspace_label_from_cwd(pl["cwd"], home_dir)
                    if ts_ms and turn_anchor_ms == 0:
                        turn_anchor_ms = ts_ms
                    continue

                ptype = str(pl.get("type") or "")
                if etype == "response_item":
                    if ptype == "reasoning":
                        last_phase = "reasoning"
                        is_running_hint = 1
                    elif ptype in ("custom_tool_call", "function_call"):
                        last_phase = "tool_use"
                        is_running_hint = 1
                    elif ptype in ("custom_tool_call_output", "function_call_output"):
                        if ts_ms:
                            turn_anchor_ms = ts_ms
                        last_phase = "responding"
                        is_running_hint = 1
                    elif ptype == "message" and not session_title and pl.get("role") == "user":
                        content = pl.get("content")
                        if isinstance(content, list):
                            for blk in content:
                                if isinstance(blk, dict) and blk.get("type") in ("input_text", "text"):
                                    cand = _clean_title(blk.get("text"))
                                    if cand:
                                        session_title = cand
                                        break
                    continue

                if etype == "event_msg":
                    if ptype == "user_message":
                        if not session_title:
                            session_title = _clean_title(pl.get("message") or pl.get("text"))
                        if ts_ms:
                            turn_anchor_ms = ts_ms
                        last_phase = "responding"
                        is_running_hint = 1
                        continue
                    if ptype in ("task_complete", "turn_aborted"):
                        last_phase = "idle"
                        is_running_hint = 0
                        turn_anchor_ms = 0
                        continue
                    if ptype != "token_count":
                        continue

                    if ts_ms:
                        eff_ts = ts_ms
                    else:
                        if file_mtime_ms is None:
                            file_mtime_ms = int(file_path.stat().st_mtime * 1000)
                        eff_ts = file_mtime_ms
                    rl = pl.get("rate_limits")
                    if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                        rate_limit_json = json.dumps(
                            {
                                "observedAtMs": eff_ts,
                                "limitId": rl.get("limit_id") or "codex",
                                "limitName": rl.get("limit_name"),
                                "planType": rl.get("plan_type"),
                                "primary": rl.get("primary"),
                                "secondary": rl.get("secondary"),
                            },
                            ensure_ascii=False,
                        )
                    info = pl.get("info")
                    if not isinstance(info, dict):
                        continue
                    tt = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                    lu = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
                    tot_all = max(0, int(tt.get("total_tokens") or 0))
                    if tot_all > 0 and tot_all == prev_all:
                        continue
                    cur_in = max(0, int(tt.get("input_tokens") or 0))
                    cur_cr = max(0, int(tt.get("cached_input_tokens") or 0))
                    cur_cw = max(0, int(tt.get("cache_write_input_tokens") or 0))
                    cur_out = max(0, int(tt.get("output_tokens") or 0))
                    cur_reas = max(0, int(tt.get("reasoning_output_tokens") or 0))

                    if prev_all > 0 and tot_all > prev_all:
                        d_in_raw = max(0, cur_in - prev_in)
                        d_cr = max(0, cur_cr - prev_cr)
                        d_cw = max(0, cur_cw - prev_cw)
                        d_out = max(0, cur_out - prev_out)
                        d_reas = max(0, cur_reas - prev_reas)
                    elif lu:
                        d_in_raw = max(0, int(lu.get("input_tokens") or 0))
                        d_cr = max(0, int(lu.get("cached_input_tokens") or 0))
                        d_cw = max(0, int(lu.get("cache_write_input_tokens") or 0))
                        d_out = max(0, int(lu.get("output_tokens") or 0))
                        d_reas = max(0, int(lu.get("reasoning_output_tokens") or 0))
                    else:
                        d_in_raw, d_cr, d_cw, d_out, d_reas = cur_in, cur_cr, cur_cw, cur_out, cur_reas

                    if tot_all > 0:
                        prev_in, prev_cr, prev_cw, prev_out, prev_reas, prev_all = (
                            cur_in, cur_cr, cur_cw, cur_out, cur_reas, tot_all
                        )
                    fresh_in = (
                        max(0, d_in_raw - d_cr - d_cw)
                        if d_cw > 0 and d_in_raw >= (d_cr + d_cw)
                        else max(0, d_in_raw - d_cr)
                    )
                    if (fresh_in + d_out + d_cr + d_cw) <= 0:
                        continue
                    dur_ms = _bound_turn_ms(eff_ts - turn_anchor_ms) if turn_anchor_ms > 0 else 0
                    turn_anchor_ms = eff_ts
                    events.append(
                        (
                            file_key,
                            f"codex:{line_start}",
                            eff_ts,
                            "codex",
                            last_model,
                            session_id,
                            ws_id,
                            ws_label,
                            fresh_in,
                            d_out,
                            d_cr,
                            d_cw,
                            d_reas,
                            dur_ms,
                            "openai",
                            "token_count",
                            None,
                        )
                    )
    except OSError as exc:
        _debug_log("Codex file parse error %s: %s", file_path, exc)

    next_state = dict(state)
    next_state.update(
        {
            "session_id": session_id,
            "workspace_id": ws_id,
            "workspace_label": ws_label,
            "last_model": last_model,
            "session_title": session_title,
            "last_event_ts_ms": last_event_ts_ms,
            "last_phase": last_phase,
            "is_running_hint": is_running_hint,
            "turn_anchor_ms": turn_anchor_ms,
            "prev_tot_in": prev_in,
            "prev_tot_cr": prev_cr,
            "prev_tot_cw": prev_cw,
            "prev_tot_out": prev_out,
            "prev_tot_reas": prev_reas,
            "prev_tot_all": prev_all,
            "rate_limit_json": rate_limit_json,
        }
    )
    return events, [], end_offset, next_state


def _parse_antigravity_chunk(
    file_path: pathlib.Path,
    file_key: str,
    home_dir: pathlib.Path,
    start_offset: int,
    state: Dict[str, Any],
) -> Tuple[List[Tuple[Any, ...]], List[Tuple[int, str, str]], int, Dict[str, Any]]:
    events: List[Tuple[Any, ...]] = []
    duration_backfills: List[Tuple[int, str, str]] = []
    brain_id = file_path.parent.parent.parent.name
    session_id = state.get("session_id") or brain_id
    ws_id = state.get("workspace_id") or "unbound"
    ws_label = state.get("workspace_label") or "Unbound workspace"
    last_model = state.get("last_model") or ""
    session_title = state.get("session_title") or ""
    last_event_ts_ms = int(state.get("last_event_ts_ms") or 0)
    last_phase = str(state.get("last_phase") or "idle")
    is_running_hint = int(state.get("is_running_hint") or 0)
    pending_key = str(state.get("pending_dedup_key") or "")
    pending_start = int(state.get("pending_start_ms") or 0)
    end_offset = start_offset

    file_mtime_ms: Optional[int] = None
    try:
        with file_path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                line_start = end_offset
                end_offset += len(raw)
                has_tok = (b'"input_tokens"' in raw) or (b'"output_tokens"' in raw)
                need_meta = (
                    (ws_id == "unbound" and (b'"workspacePaths"' in raw or b"Active Workspaces" in raw))
                    or (not session_title and b'"USER_INPUT"' in raw)
                    or bool(pending_key)
                    or b'"created_at"' in raw
                )
                if not has_tok and not need_meta:
                    continue
                try:
                    obj = json.loads(raw)
                except UnicodeDecodeError:
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="ignore"))
                    except (ValueError, json.JSONDecodeError):
                        continue
                except (ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(obj, dict):
                    continue

                stype_raw = str(obj.get("type") or "")
                ts_ms = _parse_ts_ms(obj.get("created_at") or obj.get("timestamp"))
                if ts_ms:
                    last_event_ts_ms = max(last_event_ts_ms, ts_ms)

                # Backfill duration_ms on previous PLANNER_RESPONSE when a non-human follow-up step starts
                if pending_key and pending_start > 0 and ts_ms and ts_ms >= pending_start:
                    if stype_raw != "USER_INPUT":
                        dur = _bound_turn_ms(ts_ms - pending_start)
                        if dur > 0:
                            if events and events[-1][1] == pending_key:
                                prev_t = events[-1]
                                events[-1] = (*prev_t[:13], dur, *prev_t[14:])
                            else:
                                duration_backfills.append((dur, file_key, pending_key))
                    pending_key = ""
                    pending_start = 0

                if ws_id == "unbound":
                    wpaths = obj.get("workspacePaths")
                    if isinstance(wpaths, list) and wpaths and isinstance(wpaths[0], str):
                        ws_id, ws_label = _workspace_label_from_cwd(wpaths[0], home_dir)
                    elif isinstance(obj.get("content"), str):
                        m_ws = _AG_ACTIVE_WS_RE.search(obj["content"][:4096])
                        if m_ws:
                            ws_id, ws_label = _workspace_label_from_cwd(m_ws.group(1).strip(), home_dir)
                    elif isinstance(obj.get("tool_calls"), list):
                        for tc in obj["tool_calls"][:4]:
                            if not isinstance(tc, dict):
                                continue
                            targs = tc.get("args")
                            if isinstance(targs, dict):
                                raw_p = str(targs.get("Path") or targs.get("DirectoryPath") or targs.get("SearchPath") or "").strip().strip('"')
                                if "/code/" in raw_p:
                                    parts = raw_p.split("/code/", 1)[1].split("/")
                                    if len(parts) >= 2 and parts[1]:
                                        ws_id, ws_label = _workspace_label_from_cwd(parts[1], home_dir)
                                        break

                if stype_raw == "USER_INPUT":
                    if not session_title:
                        session_title = _clean_title(obj.get("content"))
                    last_phase = "responding"
                    is_running_hint = 1
                elif stype_raw == "PLANNER_RESPONSE":
                    has_tools = bool(obj.get("tool_calls"))
                    last_phase = "tool_use" if has_tools else "idle"
                    is_running_hint = 1 if has_tools else 0
                elif stype_raw in ("GENERIC", "SYSTEM_MESSAGE"):
                    last_phase = "tool_use"
                    is_running_hint = 1

                if not has_tok:
                    continue
                in_tok = max(0, int(obj.get("input_tokens") or 0))
                out_tok = max(0, int(obj.get("output_tokens") or 0))
                cr_tok = max(0, int(obj.get("cache_read_tokens") or 0))
                cw_tok = max(0, int(obj.get("cache_write_tokens") or 0))
                reas_tok = max(0, int(obj.get("thinking_tokens") or obj.get("reasoning_tokens") or 0))
                if (in_tok + out_tok + cr_tok + cw_tok) <= 0:
                    continue
                raw_model = str(obj.get("model") or "").strip()
                if raw_model:
                    last_model = raw_model
                model = raw_model or last_model or "gemini-antigravity"
                if ts_ms:
                    eff_ts = ts_ms
                else:
                    if file_mtime_ms is None:
                        file_mtime_ms = int(file_path.stat().st_mtime * 1000)
                    eff_ts = file_mtime_ms
                step_idx = obj.get("step_index")
                stype = stype_raw.lower() or "step"
                dedup_key = f"ag:{step_idx if step_idx is not None else line_start}:{stype}"
                if stype_raw == "PLANNER_RESPONSE" and obj.get("tool_calls"):
                    pending_key = dedup_key
                    pending_start = eff_ts
                events.append(
                    (
                        file_key,
                        dedup_key,
                        eff_ts,
                        "antigravity",
                        model,
                        session_id,
                        ws_id,
                        ws_label,
                        in_tok,
                        out_tok,
                        cr_tok,
                        cw_tok,
                        reas_tok,
                        0,
                        "google",
                        stype,
                        None,
                    )
                )
    except OSError as exc:
        _debug_log("Antigravity file parse error %s: %s", file_path, exc)

    next_state = dict(state)
    next_state.update(
        {
            "session_id": session_id,
            "workspace_id": ws_id,
            "workspace_label": ws_label,
            "last_model": last_model,
            "session_title": session_title,
            "last_event_ts_ms": last_event_ts_ms,
            "last_phase": last_phase,
            "is_running_hint": is_running_hint,
            "pending_dedup_key": pending_key,
            "pending_start_ms": pending_start,
        }
    )
    return events, duration_backfills, end_offset, next_state


def _parse_pi_chunk(
    file_path: pathlib.Path,
    file_key: str,
    home_dir: pathlib.Path,
    start_offset: int,
    state: Dict[str, Any],
) -> Tuple[List[Tuple[Any, ...]], List[Tuple[int, str, str]], int, Dict[str, Any]]:
    events: List[Tuple[Any, ...]] = []
    pi_stem = file_path.stem
    pi_default_id = pi_stem.rsplit("_", 1)[1].strip() if "_" in pi_stem and pi_stem.rsplit("_", 1)[1].strip() else pi_stem
    session_id = state.get("session_id") or f"pi:{pi_default_id}"
    ws_id = state.get("workspace_id") or "unbound"
    ws_label = state.get("workspace_label") or "Unbound workspace"
    last_model = state.get("last_model") or ""
    session_title = state.get("session_title") or ""
    last_event_ts_ms = int(state.get("last_event_ts_ms") or 0)
    last_phase = str(state.get("last_phase") or "idle")
    is_running_hint = int(state.get("is_running_hint") or 0)
    end_offset = start_offset

    file_mtime_ms: Optional[int] = None
    try:
        with file_path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                line_start = end_offset
                end_offset += len(raw)
                has_usage = b'"usage"' in raw
                is_meta = (
                    (ws_id == "unbound" and b'"session"' in raw)
                    or b'"toolResult"' in raw
                    or (not session_title and b'"user"' in raw)
                )
                if not has_usage and not is_meta:
                    continue
                try:
                    obj = json.loads(raw)
                except UnicodeDecodeError:
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="ignore"))
                    except (ValueError, json.JSONDecodeError):
                        continue
                except (ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                outer_ts = _parse_ts_ms(obj.get("timestamp"))
                if outer_ts:
                    last_event_ts_ms = max(last_event_ts_ms, outer_ts)
                if obj.get("type") == "session":
                    if isinstance(obj.get("id"), str) and obj["id"].strip():
                        session_id = f"pi:{obj['id'].strip()}"
                    if isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                        ws_id, ws_label = _workspace_label_from_cwd(obj["cwd"], home_dir)
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role") or "")
                if role == "user":
                    if not session_title:
                        session_title = _extract_claude_text(msg)
                    last_phase = "responding"
                    is_running_hint = 1
                elif role == "toolResult":
                    last_phase = "tool_use"
                    is_running_hint = 1
                if not has_usage:
                    continue
                stop_r = str(msg.get("stopReason") or "").lower()
                if stop_r in ("stop", "end_turn"):
                    last_phase = "idle"
                    is_running_hint = 0
                else:
                    last_phase = "tool_use"
                    is_running_hint = 1
                u = msg.get("usage")
                if not isinstance(u, dict):
                    continue
                in_tok = max(0, int(u.get("input") or 0))
                out_tok = max(0, int(u.get("output") or 0))
                cr_tok = max(0, int(u.get("cacheRead") or 0))
                cw_tok = max(0, int(u.get("cacheWrite") or 0))
                reas_tok = max(0, int(u.get("reasoning") or 0))
                if (in_tok + out_tok + cr_tok + cw_tok) <= 0:
                    continue
                model = str(msg.get("model") or last_model or "pi-unknown").strip()
                last_model = model
                provider = str(msg.get("provider") or "pi").strip()
                cost_obj = u.get("cost") if isinstance(u.get("cost"), dict) else {}
                prov_cost: Optional[float] = None
                if cost_obj.get("totalFromProvider"):
                    try:
                        cval = float(cost_obj.get("total") or 0.0)
                        if cval > 0.0:
                            prov_cost = cval
                    except (TypeError, ValueError):
                        prov_cost = None
                start_ms = _parse_ts_ms(msg.get("timestamp"))
                if outer_ts:
                    eff_ts = outer_ts
                elif start_ms:
                    eff_ts = start_ms
                else:
                    if file_mtime_ms is None:
                        file_mtime_ms = int(file_path.stat().st_mtime * 1000)
                    eff_ts = file_mtime_ms
                dur_ms = _bound_turn_ms(eff_ts - start_ms) if (outer_ts and start_ms and outer_ts > start_ms) else 0
                dedup_key = f"pi:{obj.get('id') or line_start}"
                events.append(
                    (
                        file_key,
                        dedup_key,
                        eff_ts,
                        "pi",
                        model,
                        session_id,
                        ws_id,
                        ws_label,
                        in_tok,
                        out_tok,
                        cr_tok,
                        cw_tok,
                        reas_tok,
                        dur_ms,
                        provider,
                        "message",
                        prov_cost,
                    )
                )
    except OSError as exc:
        _debug_log("Pi file parse error %s: %s", file_path, exc)

    next_state = dict(state)
    next_state.update(
        {
            "session_id": session_id,
            "workspace_id": ws_id,
            "workspace_label": ws_label,
            "last_model": last_model,
            "session_title": session_title,
            "last_event_ts_ms": last_event_ts_ms,
            "last_phase": last_phase,
            "is_running_hint": is_running_hint,
        }
    )
    return events, [], end_offset, next_state


def _load_existing_states(conn: sqlite3.Connection, fkeys: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not fkeys:
        return out
    for i in range(0, len(fkeys), 400):
        chunk = fkeys[i : i + 400]
        ph = ",".join("?" for _ in chunk)
        cur = conn.execute(
            f"""
            SELECT file_path, agent, mtime_ns, size_bytes, last_offset,
                   session_id, workspace_id, workspace_label, last_model,
                   session_title, last_event_ts_ms, last_phase, is_running_hint,
                   turn_anchor_ms, pending_dedup_key, pending_start_ms,
                   prev_tot_in, prev_tot_cr, prev_tot_cw, prev_tot_out,
                   prev_tot_reas, prev_tot_all, rate_limit_json
            FROM scanned_files
            WHERE file_path IN ({ph})
            """,
            chunk,
        )
        for row in cur.fetchall():
            out[str(row[0])] = {
                "agent": row[1],
                "mtime_ns": int(row[2]),
                "size_bytes": int(row[3]),
                "last_offset": int(row[4]),
                "session_id": str(row[5]),
                "workspace_id": str(row[6]),
                "workspace_label": str(row[7]),
                "last_model": str(row[8]),
                "session_title": str(row[9]),
                "last_event_ts_ms": int(row[10]),
                "last_phase": str(row[11]),
                "is_running_hint": int(row[12]),
                "turn_anchor_ms": int(row[13]),
                "pending_dedup_key": str(row[14]),
                "pending_start_ms": int(row[15]),
                "prev_tot_in": int(row[16]),
                "prev_tot_cr": int(row[17]),
                "prev_tot_cw": int(row[18]),
                "prev_tot_out": int(row[19]),
                "prev_tot_reas": int(row[20]),
                "prev_tot_all": int(row[21]),
                "rate_limit_json": str(row[22]),
            }
    return out


def _try_fast_stat_verify_discovery(
    conn: sqlite3.Connection,
    home_real: str,
    existing_sig: Mapping[str, Tuple[str, int, int]],
) -> Optional[Tuple[Set[str], List[Tuple[str, str, str, int, int, bool]], List[str]]]:
    """Direct os.stat freshness verification against persisted watched_dirs + known files (~3 ms).

    Avoids importing lens_data._native / ctypes / schema on 0-dirty-file Restart-Cold while
    remaining 100% exact for both Native ON and AGENT_LENS_NO_NATIVE=1. Returns
    `(seen_keys, dirty_items, stale_keys)` if all watched directories are unchanged and no
    known file vanished/changed type; otherwise returns `None` to trigger full directory discovery.
    """
    if not existing_sig:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = 'watched_dirs_v1'").fetchone()
    if row is None:
        return None
    try:
        parsed = json.loads(str(row[0]))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("home") != home_real:
        return None
    raw_dirs = parsed.get("dirs")
    if not isinstance(raw_dirs, list) or not raw_dirs:
        return None

    _stat = os.stat
    _isreg = stat.S_ISREG

    # 1. Verify EVERY watched directory / missing-candidate path is unchanged
    for entry in raw_dirs:
        p = str(entry[0])
        exp_mtime = int(entry[1])
        if exp_mtime == -1:
            try:
                _stat(p)
                return None
            except OSError:
                continue
        else:
            try:
                if int(_stat(p).st_mtime_ns) != exp_mtime:
                    return None
            except OSError:
                return None

    # 2. Verify EVERY known file; any deletion or type change falls back to full discovery
    dirty_items: List[Tuple[str, str, str, int, int, bool]] = []
    for fkey, (agent, prev_mtime, prev_size) in existing_sig.items():
        try:
            st = _stat(fkey)
        except OSError:
            return None
        if not _isreg(st.st_mode):
            return None
        cur_mtime = int(st.st_mtime_ns)
        cur_size = int(st.st_size)
        if cur_mtime != prev_mtime or cur_size != prev_size:
            dirty_items.append((agent, fkey, fkey, cur_mtime, cur_size, True))

    return set(existing_sig.keys()), dirty_items, []


def _sync_usage_index_inner(
    home: pathlib.Path,
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    force: bool = False,
    keep_conn: bool = False,
) -> Tuple[Dict[str, Any], Optional[sqlite3.Connection]]:
    home_real = os.path.realpath(str(home))
    cache_key = f"{home_real}|{os.path.realpath(str(resolve_agent_lens_home(agent_lens_home)))}"
    now_mono = time.monotonic()

    with _USAGE_LOCK:
        last_ts = _LAST_SYNC_TS.get(cache_key)
        if not force and last_ts is not None and (now_mono - last_ts) < _SYNC_MIN_INTERVAL_SEC:
            return {"scanMs": 0.0, "filesTotal": 0, "filesReparsed": 0, "skippedThrottle": True}, None

        t0 = time.perf_counter()
        conn = _open_cache_db(agent_lens_home)
        close_conn = True
        try:
            existing_sig: Dict[str, Tuple[str, int, int]] = {
                str(r[0]): (str(r[1]), int(r[2]), int(r[3]))
                for r in conn.execute("SELECT file_path, agent, mtime_ns, size_bytes FROM scanned_files").fetchall()
            }

            watched_dirs_to_store: Optional[List[Tuple[str, int]]] = None
            fast_res = _try_fast_stat_verify_discovery(conn, home_real, existing_sig)
            if fast_res is not None:
                seen_keys, dirty_items, stale_keys = fast_res
            else:
                discovered, watched_dirs_to_store = _discover_agent_log_files_with_stat(
                    home, collect_watched_dirs=True
                )
                seen_keys = set()
                dirty_items = []
                for agent, raw_p, fkey, mtime_ns, size_bytes in discovered:
                    if fkey in seen_keys:
                        continue
                    seen_keys.add(fkey)
                    prev_sig = existing_sig.get(fkey)
                    if prev_sig is not None and prev_sig[1] == mtime_ns and prev_sig[2] == size_bytes:
                        continue
                    dirty_items.append((agent, raw_p, fkey, mtime_ns, size_bytes, prev_sig is not None))
                stale_keys = [k for k in existing_sig if k not in seen_keys]

            if not dirty_items and not stale_keys:
                if watched_dirs_to_store is not None:
                    # Save watched_dirs_v1 after first full scan (e.g. post Rev 2->3 migration) so future Restart-Cold uses fast stat check
                    try:
                        conn.execute(
                            "INSERT OR REPLACE INTO meta(key, value) VALUES('watched_dirs_v1', ?)",
                            (
                                json.dumps(
                                    {"home": home_real, "dirs": [[p, m] for p, m in watched_dirs_to_store]},
                                    separators=(",", ":"),
                                ),
                            ),
                        )
                        conn.commit()
                    except sqlite3.Error as wd_exc:
                        _debug_log("watched_dirs_v1 save skipped: %s", wd_exc)
                _LAST_SYNC_TS[cache_key] = time.monotonic()
                stats = {
                    "scanMs": round((time.perf_counter() - t0) * 1000.0, 1),
                    "filesTotal": len(seen_keys),
                    "filesReparsed": 0,
                    "skippedThrottle": False,
                }
                if keep_conn:
                    close_conn = False
                    return stats, conn
                return stats, None

            existing_dirty_keys = [it[2] for it in dirty_items if it[5]]
            prev_states = _load_existing_states(conn, existing_dirty_keys)

            parsers = {
                "claude": _parse_claude_chunk,
                "codex": _parse_codex_chunk,
                "antigravity": _parse_antigravity_chunk,
                "pi": _parse_pi_chunk,
            }

            truncated_fkeys: List[str] = []
            all_backfills: List[Tuple[int, str, str]] = []
            all_rows: List[Tuple[Any, ...]] = []
            all_scanned_rows: List[Tuple[Any, ...]] = []
            dirty_file_rollups: List[str] = []
            appended_upsert_checks: List[Tuple[str, List[str]]] = []
            affected_hours: Set[int] = set()

            parse_jobs: List[Tuple[str, str, str, int, int, int, Dict[str, Any], bool, Optional[Dict[str, Any]]]] = []
            manifest_entries: List[Dict[str, Any]] = []
            total_unread_bytes = 0
            for agent, raw_p, fkey, mtime_ns, size_bytes, is_existing in dirty_items:
                prev = prev_states.get(fkey) if is_existing else None
                if prev is not None and size_bytes >= prev["size_bytes"] and prev["last_offset"] > 0:
                    start_offset = prev["last_offset"]
                    state = dict(prev)
                    truncated = False
                else:
                    start_offset = 0
                    state = {}
                    truncated = prev is not None
                    if truncated:
                        truncated_fkeys.append(fkey)
                total_unread_bytes += max(0, size_bytes - start_offset)
                parse_jobs.append((agent, raw_p, fkey, mtime_ns, size_bytes, start_offset, state, truncated, prev))
                manifest_entries.append(
                    {
                        "agent": agent,
                        "path": raw_p,
                        "fkey": fkey,
                        "start_offset": start_offset,
                        "mtime_ms": int(mtime_ns // 1_000_000),
                        "state": state,
                    }
                )

            # Avoid paying ~20 ms cold import of lens_data._native for tiny (<256 KB) live incremental appends
            should_import_native = (total_unread_bytes >= 262_144) or (len(parse_jobs) >= 16)
            native_scan_fn = _load_native_usage_scanner(force_import=should_import_native)
            native_results: Optional[List[Dict[str, Any]]] = None
            if native_scan_fn is not None and manifest_entries:
                native_results = native_scan_fn(manifest_entries, max_threads=8, home_dir=home)
                if native_results is not None and len(native_results) != len(parse_jobs):
                    native_results = None

            for idx, (agent, raw_p, fkey, mtime_ns, size_bytes, start_offset, state, truncated, prev) in enumerate(parse_jobs):
                nres = native_results[idx] if native_results is not None else None
                if nres is not None and not nres.get("fallback") and not nres.get("io_error"):
                    rows = nres["rows"]
                    backfills = nres["backfills"]
                    end_offset = int(nres["end_offset"])
                    next_state = nres["next_state"]
                else:
                    rows, backfills, end_offset, next_state = parsers[agent](
                        pathlib.Path(raw_p), fkey, home, start_offset, state
                    )

                if backfills:
                    all_backfills.extend(backfills)
                if rows:
                    all_rows.extend(rows)
                    for r in rows:
                        affected_hours.add(int(r[2]) // HOUR_MS)
                    if start_offset > 0 and prev is not None:
                        appended_upsert_checks.append((fkey, [str(r[1]) for r in rows]))
                if truncated or rows or backfills:
                    dirty_file_rollups.append(fkey)

                all_scanned_rows.append(
                    (
                        fkey,
                        agent,
                        mtime_ns,
                        size_bytes,
                        int(end_offset),
                        str(next_state.get("session_id") or ""),
                        str(next_state.get("workspace_id") or "unbound"),
                        str(next_state.get("workspace_label") or "Unbound workspace"),
                        str(next_state.get("last_model") or ""),
                        str(next_state.get("session_title") or ""),
                        int(next_state.get("last_event_ts_ms") or int(mtime_ns // 1_000_000)),
                        str(next_state.get("last_phase") or "idle"),
                        int(next_state.get("is_running_hint") or 0),
                        int(next_state.get("turn_anchor_ms") or 0),
                        str(next_state.get("pending_dedup_key") or ""),
                        int(next_state.get("pending_start_ms") or 0),
                        int(next_state.get("prev_tot_in") or 0),
                        int(next_state.get("prev_tot_cr") or 0),
                        int(next_state.get("prev_tot_cw") or 0),
                        int(next_state.get("prev_tot_out") or 0),
                        int(next_state.get("prev_tot_reas") or 0),
                        int(next_state.get("prev_tot_all") or 0),
                        str(next_state.get("rate_limit_json") or ""),
                    )
                )

            was_empty = len(existing_sig) == 0
            prev_iso = conn.isolation_level
            conn.isolation_level = None
            try:
                conn.execute("BEGIN IMMEDIATE")

                # Collect affected hours from deleted/truncated files BEFORE removing their rows
                if not was_empty:
                    old_event_fkeys = list(dict.fromkeys([*stale_keys, *truncated_fkeys]))
                    for i in range(0, len(old_event_fkeys), 400):
                        chunk = old_event_fkeys[i : i + 400]
                        ph = ",".join("?" for _ in chunk)
                        for (h_ep,) in conn.execute(
                            f"SELECT DISTINCT ts_ms / 3600000 FROM usage_events WHERE file_path IN ({ph})",
                            chunk,
                        ).fetchall():
                            affected_hours.add(int(h_ep))
                    for fk_chk, dkeys in appended_upsert_checks:
                        for i in range(0, len(dkeys), 400):
                            chunk = dkeys[i : i + 400]
                            ph = ",".join("?" for _ in chunk)
                            for (h_ep,) in conn.execute(
                                f"SELECT DISTINCT ts_ms / 3600000 FROM usage_events WHERE file_path = ? AND dedup_key IN ({ph})",
                                [fk_chk, *chunk],
                            ).fetchall():
                                affected_hours.add(int(h_ep))
                    for _, bf_fkey, bf_dkey in all_backfills:
                        row_h = conn.execute(
                            "SELECT ts_ms / 3600000 FROM usage_events WHERE file_path = ? AND dedup_key = ?",
                            (bf_fkey, bf_dkey),
                        ).fetchone()
                        if row_h is not None:
                            affected_hours.add(int(row_h[0]))

                if stale_keys:
                    stale_params = [(k,) for k in stale_keys]
                    conn.executemany("DELETE FROM scanned_files WHERE file_path = ?", stale_params)
                    conn.executemany("DELETE FROM usage_events WHERE file_path = ?", stale_params)
                    conn.executemany("DELETE FROM usage_file_rollups WHERE file_path = ?", stale_params)

                if truncated_fkeys:
                    conn.executemany(
                        "DELETE FROM usage_events WHERE file_path = ?",
                        [(k,) for k in truncated_fkeys],
                    )

                if all_backfills:
                    conn.executemany(
                        "UPDATE usage_events SET duration_ms = ? WHERE file_path = ? AND dedup_key = ? AND duration_ms = 0",
                        all_backfills,
                    )

                bulk_defer_idx = was_empty and len(all_rows) >= 2000
                if bulk_defer_idx:
                    for idx_name, _ in _USAGE_EVENTS_SECONDARY_INDEXES:
                        conn.execute(f"DROP INDEX IF EXISTS {idx_name}")

                if all_rows:
                    conn.executemany(
                        """
                        INSERT INTO usage_events (
                            file_path, dedup_key, ts_ms, agent, model, session_id,
                            workspace_id, workspace_label,
                            input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                            reasoning_tokens, duration_ms, provider, source_kind, provider_cost_usd
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(file_path, dedup_key) DO UPDATE SET
                            ts_ms = MAX(ts_ms, excluded.ts_ms),
                            model = excluded.model,
                            workspace_id = CASE WHEN excluded.workspace_id != 'unbound' THEN excluded.workspace_id ELSE workspace_id END,
                            workspace_label = CASE WHEN excluded.workspace_id != 'unbound' THEN excluded.workspace_label ELSE workspace_label END,
                            input_tokens = MAX(input_tokens, excluded.input_tokens),
                            output_tokens = MAX(output_tokens, excluded.output_tokens),
                            cache_read_tokens = MAX(cache_read_tokens, excluded.cache_read_tokens),
                            cache_write_tokens = MAX(cache_write_tokens, excluded.cache_write_tokens),
                            reasoning_tokens = MAX(reasoning_tokens, excluded.reasoning_tokens),
                            duration_ms = MAX(duration_ms, excluded.duration_ms),
                            provider_cost_usd = COALESCE(excluded.provider_cost_usd, provider_cost_usd)
                        """,
                        all_rows,
                    )

                if bulk_defer_idx:
                    for _, idx_ddl in _USAGE_EVENTS_SECONDARY_INDEXES:
                        conn.execute(idx_ddl)

                if all_scanned_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO scanned_files (
                            file_path, agent, mtime_ns, size_bytes, last_offset,
                            session_id, workspace_id, workspace_label, last_model,
                            session_title, last_event_ts_ms, last_phase, is_running_hint,
                            turn_anchor_ms, pending_dedup_key, pending_start_ms,
                            prev_tot_in, prev_tot_cr, prev_tot_cw, prev_tot_out,
                            prev_tot_reas, prev_tot_all, rate_limit_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        all_scanned_rows,
                    )

                if was_empty:
                    _backfill_all_rollups_in_tx(conn)
                else:
                    _refresh_hour_rollups_in_tx(conn, affected_hours)
                    _refresh_file_rollups_in_tx(conn, dirty_file_rollups)
                    _refresh_codex_quota_meta_in_tx(conn)
                    _refresh_rollup_filter_meta_in_tx(conn)

                if watched_dirs_to_store is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES('watched_dirs_v1', ?)",
                        (
                            json.dumps(
                                {"home": home_real, "dirs": [[p, m] for p, m in watched_dirs_to_store]},
                                separators=(",", ":"),
                            ),
                        ),
                    )

                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error as rb_exc:
                    _debug_log("Rollback skipped after usage sync error: %s", rb_exc)
                raise
            finally:
                conn.isolation_level = prev_iso

            with _USAGE_QUERY_CACHE_LOCK:
                _USAGE_QUERY_CACHE.clear()
            _LAST_SYNC_TS[cache_key] = time.monotonic()
            stats = {
                "scanMs": round((time.perf_counter() - t0) * 1000.0, 1),
                "filesTotal": len(seen_keys),
                "filesReparsed": len(dirty_items),
                "skippedThrottle": False,
            }
            if keep_conn:
                close_conn = False
                return stats, conn
            return stats, None
        finally:
            if close_conn:
                conn.close()


def sync_usage_index(
    home_dir: Optional[pathlib.Path] = None,
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Incrementally index all local agent log files into usage_cache_v1.sqlite."""
    home = (home_dir or pathlib.Path.home()).expanduser()
    stats, _ = _sync_usage_index_inner(home, agent_lens_home=agent_lens_home, force=force, keep_conn=False)
    return stats


_DEFAULT_SYNC_USAGE_INDEX = sync_usage_index


def _resolve_date_window(
    range_key: str,
    start_str: str = "",
    end_str: str = "",
    now_dt: Optional[datetime] = None,
) -> Tuple[str, Optional[int], Optional[int], str, str, str]:
    now_local = now_dt or datetime.now().astimezone()
    today = now_local.date()
    rk = (range_key or "7d").strip().lower()
    if rk not in ("today", "24h", "7d", "14d", "30d", "all", "custom"):
        rk = "7d"

    if rk == "today":
        start_dt = datetime(today.year, today.month, today.day, tzinfo=now_local.tzinfo)
        end_dt = start_dt + timedelta(days=1)
        return rk, int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000), today.isoformat(), today.isoformat(), "hour"
    if rk == "24h":
        end_dt = now_local
        start_dt = end_dt - timedelta(hours=24)
        return rk, int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000) + 1, start_dt.date().isoformat(), today.isoformat(), "hour"
    if rk in ("7d", "14d", "30d"):
        days = int(rk[:-1])
        start_day = today - timedelta(days=days - 1)
        start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=now_local.tzinfo)
        end_dt = datetime(today.year, today.month, today.day, tzinfo=now_local.tzinfo) + timedelta(days=1)
        return rk, int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000), start_day.isoformat(), today.isoformat(), "day"
    if rk == "custom" and _DATE_STR_RE.match(start_str) and _DATE_STR_RE.match(end_str):
        try:
            d0 = date.fromisoformat(start_str)
            d1 = date.fromisoformat(end_str)
            if d0 > d1:
                d0, d1 = d1, d0
            start_dt = datetime(d0.year, d0.month, d0.day, tzinfo=now_local.tzinfo)
            end_dt = datetime(d1.year, d1.month, d1.day, tzinfo=now_local.tzinfo) + timedelta(days=1)
            gran = "hour" if d0 == d1 else "day"
            return rk, int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000), d0.isoformat(), d1.isoformat(), gran
        except ValueError:
            rk = "7d"
    if rk == "all":
        start_day = today - timedelta(days=364)
        return "all", None, None, start_day.isoformat(), today.isoformat(), "day"
    start_day = today - timedelta(days=6)
    start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=now_local.tzinfo)
    end_dt = datetime(today.year, today.month, today.day, tzinfo=now_local.tzinfo) + timedelta(days=1)
    return "7d", int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000), start_day.isoformat(), today.isoformat(), "day"


def _load_antigravity_summaries_meta(
    home_dir: pathlib.Path,
    session_ids: Sequence[str],
    *,
    cache_conn: Optional[sqlite3.Connection] = None,
    ag_sigs: Optional[Tuple[Optional[Tuple[Any, ...]], ...]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Read-only lookup of real titles, workspaces, and running/not_fully_idle state from Antigravity DBs."""
    meta: Dict[str, Dict[str, Any]] = {}
    wanted = {s for s in session_ids if s and ":" not in s}
    cur_sigs = ag_sigs if ag_sigs is not None else _ag_summaries_stat_sigs(home_dir)
    if all(s is None for s in cur_sigs):
        return meta

    sigs_key = json.dumps(("ag-presence-v2", cur_sigs), separators=(",", ":"))
    if cache_conn is not None:
        try:
            sig_row = cache_conn.execute(
                "SELECT value FROM meta WHERE key = 'ag_summaries_sigs'"
            ).fetchone()
            if sig_row is not None and str(sig_row[0]) == sigs_key:
                c_rows = list(
                    cache_conn.execute(
                        """
                        SELECT conversation_id, title, workspace_id, workspace_label, status_raw,
                               is_turn_running, is_not_fully_idle, killed, last_modified_ms, parent_id
                        FROM ag_summaries_cache
                        WHERE killed = 0 AND (is_turn_running = 1 OR is_not_fully_idle = 1)
                        ORDER BY last_modified_ms DESC
                        LIMIT 32
                        """
                    ).fetchall()
                )
                if wanted:
                    ph = ",".join("?" for _ in wanted)
                    c_rows.extend(
                        cache_conn.execute(
                            f"""
                            SELECT conversation_id, title, workspace_id, workspace_label, status_raw,
                                   is_turn_running, is_not_fully_idle, killed, last_modified_ms, parent_id
                            FROM ag_summaries_cache
                            WHERE conversation_id IN ({ph})
                            """,
                            tuple(wanted),
                        ).fetchall()
                    )
                for r in c_rows:
                    cid = str(r[0])
                    meta[cid] = {
                        "title": str(r[1]),
                        "workspaceId": str(r[2]),
                        "workspaceLabel": str(r[3]),
                        "statusRaw": str(r[4]),
                        "isTurnRunning": bool(r[5]),
                        "isNotFullyIdle": bool(r[6]),
                        "killed": bool(r[7]),
                        "lastModifiedMs": int(r[8]),
                        "parentId": str(r[9]),
                    }
                return meta
        except sqlite3.Error as exc:
            _debug_log("ag_summaries_cache lookup skipped: %s", exc)

    all_entries: Dict[str, Dict[str, Any]] = {}
    had_error = False
    for sub in ("antigravity", "antigravity-cli", "antigravity-ide"):
        db_path = home_dir / ".gemini" / sub / "conversation_summaries.db"
        try:
            if not db_path.is_file():
                continue
        except OSError:
            continue
        con: Optional[sqlite3.Connection] = None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            cols = {str(r[1]) for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
            if "conversation_id" not in cols:
                continue
            sel_title = "COALESCE(title, '')" if "title" in cols else "''"
            sel_ws = "COALESCE(workspace_uris, '')" if "workspace_uris" in cols else "''"
            sel_st = "COALESCE(status, '')" if "status" in cols else "''"
            sel_nfi = "COALESCE(not_fully_idle, 0)" if "not_fully_idle" in cols else "0"
            sel_kill = "COALESCE(killed, 0)" if "killed" in cols else "0"
            sel_mod = "COALESCE(last_modified_time, '')" if "last_modified_time" in cols else "''"
            sel_par = "COALESCE(parent_conversation_id, '')" if "parent_conversation_id" in cols else "''"

            # Read idle copies too. A desktop stop can supersede an older
            # CLI running flag for the same session, including on cold reads.
            rows = con.execute(
                f"SELECT conversation_id, {sel_title}, {sel_ws}, {sel_st}, {sel_nfi}, {sel_kill}, {sel_mod}, {sel_par} "
                "FROM conversation_summaries"
            )
            for r in rows:
                cid = str(r[0] or "").strip()
                if not cid:
                    continue
                st_str = str(r[3] or "").upper()
                nfi = int(r[4] or 0) == 1
                killed = int(r[5] or 0) == 1
                mod_ms = _parse_ts_ms(str(r[6] or "").replace(" ", "T")) or 0
                ws_id_db, ws_lbl_db = "unbound", ""
                raw_uris = str(r[2] or "").strip()
                if raw_uris:
                    try:
                        uris = json.loads(raw_uris)
                        if isinstance(uris, list) and uris and isinstance(uris[0], str):
                            u0 = uris[0]
                            if u0.startswith("file://"):
                                u0 = u0[7:]
                            ws_id_db, ws_lbl_db = _workspace_label_from_cwd(u0, home_dir)
                    except (ValueError, json.JSONDecodeError) as exc:
                        _debug_log("Ignored malformed workspace_uris for %s: %s", cid, exc)
                entry = {
                    "title": scrub_sensitive_text(str(r[1] or "").strip())[:84],
                    "workspaceId": ws_id_db,
                    "workspaceLabel": ws_lbl_db,
                    "statusRaw": st_str,
                    "isTurnRunning": running_flag(st_str) and not killed,
                    "isNotFullyIdle": nfi and not killed,
                    "killed": killed,
                    "lastModifiedMs": mod_ms,
                    "parentId": str(r[7] or "").strip(),
                }
                prev = all_entries.get(cid)
                if prev is None or report_rank(mod_ms, killed, entry["isTurnRunning"] or nfi) >= report_rank(
                    prev["lastModifiedMs"], prev["killed"], prev["isTurnRunning"] or prev["isNotFullyIdle"],
                ):
                    all_entries[cid] = entry
        except (sqlite3.Error, OSError) as exc:
            had_error = True
            _debug_log("Antigravity summaries DB read skipped (%s): %s", db_path, exc)
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error as exc:
                    _debug_log("Ignored close error on summaries DB: %s", exc)

    if cache_conn is not None:
        if not had_error:
            try:
                prev_iso = cache_conn.isolation_level
                cache_conn.isolation_level = None
                try:
                    cache_conn.execute("BEGIN IMMEDIATE")
                    cache_conn.execute("DELETE FROM ag_summaries_cache")
                    if all_entries:
                        cache_conn.executemany(
                            """
                            INSERT OR REPLACE INTO ag_summaries_cache (
                                conversation_id, title, workspace_id, workspace_label, status_raw,
                                is_turn_running, is_not_fully_idle, killed, last_modified_ms, parent_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            [
                                (
                                    cid,
                                    e["title"],
                                    e["workspaceId"],
                                    e["workspaceLabel"],
                                    e["statusRaw"],
                                    1 if e["isTurnRunning"] else 0,
                                    1 if e["isNotFullyIdle"] else 0,
                                    1 if e["killed"] else 0,
                                    int(e["lastModifiedMs"]),
                                    e["parentId"],
                                )
                                for cid, e in all_entries.items()
                            ],
                        )
                    cache_conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES('ag_summaries_sigs', ?)",
                        (sigs_key,),
                    )
                    cache_conn.execute("COMMIT")
                except Exception as cache_exc:
                    _debug_log("ag_summaries_cache write aborted: %s", cache_exc)
                    try:
                        cache_conn.execute("ROLLBACK")
                    except sqlite3.Error as rb_exc:
                        _debug_log("ag_summaries_cache rollback skipped: %s", rb_exc)
                finally:
                    cache_conn.isolation_level = prev_iso
            except sqlite3.Error as exc:
                _debug_log("ag_summaries_cache refresh skipped: %s", exc)
        else:
            # Never cache errors: clear cached sigs so the next request retries
            try:
                cache_conn.execute("DELETE FROM meta WHERE key = 'ag_summaries_sigs'")
                cache_conn.commit()
            except sqlite3.Error as clr_exc:
                _debug_log("ag_summaries_cache clear skipped: %s", clr_exc)

    active_sorted = sorted(
        (
            (cid, e)
            for cid, e in all_entries.items()
            if (e["isTurnRunning"] or e["isNotFullyIdle"]) and not e["killed"]
        ),
        key=lambda kv: kv[1]["lastModifiedMs"],
        reverse=True,
    )[:32]
    for cid, e in active_sorted:
        meta[cid] = e
    for cid in wanted:
        if cid in all_entries:
            meta[cid] = all_entries[cid]
    return meta


def _load_codex_thread_titles(
    home_dir: pathlib.Path,
    session_ids: Sequence[str],
    *,
    cache_conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, str]:
    """Read-only lookup of human thread titles from ~/.codex/state_*.sqlite."""
    tids = [s[6:] for s in session_ids if s.startswith("codex:") and len(s) > 6]
    if not tids:
        return {}
    codex_dir = home_dir / ".codex"
    db_path = codex_dir / "state_5.sqlite"
    try:
        if not db_path.is_file():
            cands = sorted(codex_dir.glob("state_*.sqlite"), reverse=True)
            db_path = cands[0] if cands else db_path
        if not db_path.is_file():
            return {}
    except OSError:
        return {}

    codex_sig = _sqlite_db_stat_sig(db_path)
    sig_key = json.dumps(codex_sig, separators=(",", ":")) if codex_sig is not None else ""
    cached_titles: Dict[str, str] = {}
    missing_tids = list(dict.fromkeys(tids))
    if cache_conn is not None and sig_key:
        try:
            row = cache_conn.execute(
                "SELECT value FROM meta WHERE key = 'codex_titles_cache_v1'"
            ).fetchone()
            if row is not None:
                parsed = json.loads(str(row[0]))
                if isinstance(parsed, dict) and parsed.get("sig") == sig_key and isinstance(parsed.get("titles"), dict):
                    cached_titles = {str(k): str(v) for k, v in parsed["titles"].items()}
                    missing_tids = [tid for tid in missing_tids if tid not in cached_titles]
                    if not missing_tids:
                        return {f"codex:{tid}": cached_titles[tid] for tid in tids if cached_titles.get(tid)}
        except (sqlite3.Error, ValueError, json.JSONDecodeError):
            cached_titles = {}
            missing_tids = list(dict.fromkeys(tids))

    out: Dict[str, str] = {f"codex:{tid}": cached_titles[tid] for tid in tids if cached_titles.get(tid)}
    con: Optional[sqlite3.Connection] = None
    had_error = False
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(threads)").fetchall()}
        if "id" not in cols:
            return out
        title_parts = []
        if "name" in cols:
            title_parts.append("NULLIF(name, '')")
        if "title" in cols:
            title_parts.append("NULLIF(title, '')")
        if "first_user_message" in cols:
            title_parts.append("substr(COALESCE(first_user_message, ''), 1, 120)")
        if not title_parts:
            return out
        expr = f"COALESCE({', '.join(title_parts)}, '')"
        placeholders = ",".join("?" for _ in missing_tids)
        fetched: Dict[str, str] = {}
        for tid, raw_t in con.execute(
            f"SELECT id, {expr} FROM threads WHERE id IN ({placeholders})",
            tuple(missing_tids),
        ).fetchall():
            cleaned = _clean_title(raw_t)
            fetched[str(tid)] = cleaned
            if cleaned:
                out[f"codex:{tid}"] = cleaned
        for tid in missing_tids:
            cached_titles[tid] = fetched.get(tid, "")
    except (sqlite3.Error, OSError) as exc:
        had_error = True
        _debug_log("Codex state DB title read skipped: %s", exc)
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error as exc:
                _debug_log("Ignored close error on codex DB: %s", exc)

    if cache_conn is not None and sig_key and not had_error:
        try:
            if len(cached_titles) > 512:
                # Keep newest requested + slice
                keep = {tid: cached_titles.get(tid, "") for tid in tids}
                for k, v in cached_titles.items():
                    if len(keep) >= 512:
                        break
                    keep.setdefault(k, v)
                cached_titles = keep
            cache_conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('codex_titles_cache_v1', ?)",
                (json.dumps({"sig": sig_key, "titles": cached_titles}, separators=(",", ":"), ensure_ascii=False),),
            )
            cache_conn.commit()
        except sqlite3.Error as cx_cache_exc:
            _debug_log("codex_titles_cache_v1 refresh skipped: %s", cx_cache_exc)
    return out


def _build_live_sessions(
    conn: sqlite3.Connection,
    home_dir: pathlib.Path,
    now_ms: int,
    custom_models: Mapping[str, Mapping[str, float]],
    *,
    ag_sigs: Optional[Tuple[Optional[Tuple[Any, ...]], ...]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Detect currently running & recently active local sessions purely from local logs & native state DBs."""
    cutoff_ns = int((now_ms - int(LIVE_RECENT_WINDOW_SEC * 1000)) * 1_000_000)
    rows = list(
        conn.execute(
            """
            SELECT file_path, agent, mtime_ns, session_id, workspace_id, workspace_label,
                   last_model, session_title, last_event_ts_ms, last_phase, is_running_hint
            FROM scanned_files
            WHERE mtime_ns >= ?
            ORDER BY mtime_ns DESC
            LIMIT 24
            """,
            (cutoff_ns,),
        ).fetchall()
    )

    # The menu and dashboard need the same clock even for a metadata-only run.
    recent_sids = [str(r[3] or "").strip() for r in rows]
    ag_meta = _load_antigravity_summaries_meta(home_dir, recent_sids, cache_conn=conn, ag_sigs=ag_sigs)
    recent_ms = int(LIVE_RECENT_WINDOW_SEC * 1000)
    running_ms = int(LIVE_RUNNING_WINDOW_SEC * 1000)
    active_ag_ids = []
    for cid, info in ag_meta.items():
        if info["parentId"]:
            continue
        signal = live_activity(info, now_ms, recent_ms=recent_ms, running_ms=running_ms)
        if signal and signal[1]:
            active_ag_ids.append(cid)
    seen_sids = set(recent_sids)
    missing_active_ag = [cid for cid in active_ag_ids if cid not in seen_sids]
    if missing_active_ag:
        placeholders = ",".join("?" for _ in missing_active_ag)
        extra_rows = conn.execute(
            f"""
            SELECT file_path, agent, mtime_ns, session_id, workspace_id, workspace_label,
                   last_model, session_title, last_event_ts_ms, last_phase, is_running_hint
            FROM scanned_files
            WHERE session_id IN ({placeholders})
            """,
            tuple(missing_active_ag),
        ).fetchall()
        rows.extend(extra_rows)
        for er in extra_rows:
            seen_sids.add(str(er[3] or "").strip())

    codex_titles = _load_codex_thread_titles(home_dir, list(seen_sids), cache_conn=conn)

    sessions_by_id: Dict[str, Dict[str, Any]] = {}
    pricing_memo: Dict[str, Tuple[float, float, float, float]] = {}

    candidates: List[Tuple[str, str, str, str, str, str, str, str, int, Optional[Dict[str, Any]], int, int, bool, str]] = []
    cand_fpaths: List[str] = []
    seen_cand_sids: Set[str] = set()
    for row in rows:
        fpath, agent, mtime_ns, sid, ws_id, ws_label, model, title, last_ev_ms, phase, run_hint = row
        sid_s = str(sid or "").strip()
        if not sid_s or sid_s in seen_cand_sids:
            continue
        ag_info = ag_meta.get(sid_s) if str(agent) == "antigravity" else None
        if str(agent) == "antigravity":
            signal = live_activity(
                ag_info, now_ms, recent_ms=recent_ms, running_ms=running_ms,
                event_ms=int(last_ev_ms or 0), phase=str(phase or ""), running_hint=bool(run_hint),
            )
            if not signal:
                continue
            eff_last_ms, is_running, eff_phase = signal
            age_sec = (now_ms - eff_last_ms) // 1000
        else:
            eff_last_ms = max(int(mtime_ns // 1_000_000), int(last_ev_ms or 0))
            age_sec = max(0, int((now_ms - eff_last_ms) // 1000))
            if age_sec > LIVE_RECENT_WINDOW_SEC:
                continue
            is_running = bool(
                (age_sec <= 20 and phase != "idle")
                or (age_sec <= LIVE_RUNNING_WINDOW_SEC and int(run_hint or 0) == 1)
            )
            eff_phase = str(phase or ("responding" if is_running else "idle"))

        seen_cand_sids.add(sid_s)
        fpath_s = str(fpath)
        cand_fpaths.append(fpath_s)
        candidates.append(
            (
                fpath_s,
                str(agent),
                sid_s,
                str(ws_id or "unbound"),
                str(ws_label or "Unbound workspace"),
                str(model or ""),
                str(title or ""),
                eff_phase,
                eff_last_ms,
                ag_info,
                age_sec,
                int(run_hint or 0),
                is_running,
                str(phase or ""),
            )
        )

    # Pre-sort & slice top 12 candidates BEFORE fetching usage_file_rollups & recentTps!
    # Also include active Antigravity conversations without scanned_files rows in the sort pool.
    ag_only_cids = [cid for cid in active_ag_ids if cid not in seen_cand_sids]
    all_slots: List[Tuple[int, int, str, Any]] = []
    for cand in candidates:
        is_run = cand[12]
        age_s = cand[10]
        all_slots.append((0 if is_run else 1, age_s, "file", cand))
    for cid in ag_only_cids:
        info = ag_meta[cid]
        mod_ms = info["lastModifiedMs"]
        age_s = max(0, int((now_ms - mod_ms) // 1000))
        all_slots.append((0, age_s, "ag_only", (cid, info, mod_ms, age_s)))
    all_slots.sort(key=lambda x: (x[0], x[1]))
    top_slots = all_slots[:12]

    top_file_cands = [slot[3] for slot in top_slots if slot[2] == "file"]
    top_fpaths = [c[0] for c in top_file_cands]
    file_rollups_by_path: Dict[str, List[Tuple[Any, ...]]] = defaultdict(list)
    if top_fpaths:
        ph = ",".join("?" for _ in top_fpaths)
        for fr in conn.execute(
            f"""
            SELECT file_path, model, req_cnt, in_tok, out_tok, cr_tok, cw_tok,
                   prov_cost_usd, priced_in_tok, priced_out_tok, priced_cr_tok, priced_cw_tok
            FROM usage_file_rollups
            WHERE file_path IN ({ph})
            """,
            tuple(top_fpaths),
        ).fetchall():
            file_rollups_by_path[str(fr[0])].append(fr)

    for (
        fpath_s,
        agent_s,
        sid_s,
        eff_ws_id,
        eff_ws_label,
        model_s,
        title_s,
        eff_phase,
        eff_last_ms,
        ag_info,
        age_sec,
        _run_hint,
        is_running,
        _phase_raw,
    ) in top_file_cands:
        latest_model = model_s
        f_rows = file_rollups_by_path.get(fpath_s) or ()
        if not latest_model and f_rows:
            m_row = conn.execute(
                "SELECT model FROM usage_events WHERE file_path = ? AND model != '' ORDER BY ts_ms DESC, id DESC LIMIT 1",
                (fpath_s,),
            ).fetchone()
            if m_row is not None:
                latest_model = str(m_row[0] or "")

        req_count = 0
        tot_tok = 0
        out_tok_sum = 0
        cost_usd = 0.0
        for fr in f_rows:
            mdl = str(fr[1] or latest_model)
            if not latest_model and mdl:
                latest_model = mdl
            rates = pricing_memo.get(mdl)
            if rates is None:
                r_dict, _ = resolve_model_pricing(mdl, custom_models)
                rates = (
                    float(r_dict.get("input", 0.0)),
                    float(r_dict.get("output", 0.0)),
                    float(r_dict.get("cacheRead", 0.0)),
                    float(r_dict.get("cacheWrite", 0.0)),
                )
                pricing_memo[mdl] = rates
            req_count += int(fr[2])
            tot_tok += int(fr[3]) + int(fr[4]) + int(fr[5]) + int(fr[6])
            out_tok_sum += int(fr[4])
            cost_usd += float(fr[7]) + (
                (int(fr[8]) * rates[0])
                + (int(fr[9]) * rates[1])
                + (int(fr[10]) * rates[2])
                + (int(fr[11]) * rates[3])
            ) / 1_000_000.0

        recent_tps: Optional[float] = None
        if req_count > 0:
            tps_rows = conn.execute(
                """
                SELECT output_tokens, duration_ms
                FROM usage_events
                WHERE file_path = ? AND duration_ms >= ? AND output_tokens >= ?
                ORDER BY ts_ms DESC, id DESC
                LIMIT 8
                """,
                (fpath_s, MIN_VALID_TURN_MS, MIN_TPS_OUTPUT_TOKENS),
            ).fetchall()
            if tps_rows:
                timed_out = sum(int(r[0]) for r in tps_rows)
                timed_ms = sum(int(r[1]) for r in tps_rows)
                recent_tps = compute_effective_tps(timed_out, timed_ms)

        if ag_info and ag_info["workspaceLabel"] and eff_ws_id == "unbound":
            eff_ws_id = ag_info["workspaceId"]
            eff_ws_label = ag_info["workspaceLabel"]

        eff_title = (
            (ag_info["title"] if ag_info and ag_info["title"] else "")
            or codex_titles.get(sid_s, "")
            or title_s.strip()
            or sid_s
        )

        sessions_by_id[sid_s] = {
            "sessionId": sid_s,
            "agent": agent_s,
            "agentLabel": AGENT_LABELS.get(agent_s, agent_s),
            "model": latest_model or "unknown",
            "workspaceId": eff_ws_id,
            "workspaceLabel": eff_ws_label,
            "title": eff_title,
            "status": "running" if is_running else "recent",
            "phase": eff_phase,
            "lastActivityIso": ts_to_iso(eff_last_ms / 1000.0),
            "ageSeconds": age_sec,
            "requests": req_count,
            "totalTokens": tot_tok,
            "outputTokens": out_tok_sum,
            "costUsd": round(cost_usd, 6),
            "recentTps": recent_tps,
        }

    # Include active Antigravity conversations in top_slots that haven't logged a token event yet
    for _, _, kind, payload_slot in top_slots:
        if kind != "ag_only":
            continue
        cid, info, mod_ms, age_s = payload_slot
        if cid in sessions_by_id:
            continue
        sessions_by_id[cid] = {
            "sessionId": cid,
            "agent": "antigravity",
            "agentLabel": "Antigravity",
            "model": "antigravity",
            "workspaceId": info["workspaceId"] or "unbound",
            "workspaceLabel": info["workspaceLabel"] or "Unbound workspace",
            "title": info["title"] or cid,
            "status": "running",
            "phase": "responding" if info["isTurnRunning"] else "bg_task",
            "lastActivityIso": ts_to_iso(mod_ms / 1000.0),
            "ageSeconds": age_s,
            "requests": 0,
            "totalTokens": 0,
            "outputTokens": 0,
            "costUsd": 0.0,
            "recentTps": None,
        }

    items = sorted(
        sessions_by_id.values(),
        key=lambda x: (0 if x["status"] == "running" else 1, x["ageSeconds"]),
    )[:12]
    running = [s for s in items if s["status"] == "running"]
    tps_vals = [float(s["recentTps"]) for s in running if s["recentTps"] is not None]
    live_tps = round(sum(tps_vals) / len(tps_vals), 1) if tps_vals else None
    live_summary = {
        "runningCount": len(running),
        "recentCount": len(items),
        "liveEffectiveTps": live_tps,
    }
    return items, live_summary


def _build_5h_blocks(
    events: Sequence[Dict[str, Any]],
    now_ms: int,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    if not events:
        return None, []
    ordered = sorted(events, key=lambda e: e["tsMs"])
    blocks: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None

    for ev in ordered:
        ts = ev["tsMs"]
        if cur is None or ts >= cur["_endMs"]:
            hour_floor = (ts // 3_600_000) * 3_600_000
            cur = {
                "_startMs": hour_floor,
                "_endMs": hour_floor + FIVE_HOURS_MS,
                "requests": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "costUsd": 0.0,
                "timedOut": 0,
                "timedMs": 0,
                "_models": set(),
                "_agents": set(),
            }
            blocks.append(cur)
        cur["requests"] += 1
        cur["inputTokens"] += ev["inputTokens"]
        cur["outputTokens"] += ev["outputTokens"]
        cur["cacheReadTokens"] += ev["cacheReadTokens"]
        cur["cacheWriteTokens"] += ev["cacheWriteTokens"]
        cur["reasoningTokens"] += ev["reasoningTokens"]
        cur["totalTokens"] += ev["totalTokens"]
        cur["costUsd"] += ev["costUsd"]
        if ev["durationMs"] >= MIN_VALID_TURN_MS and ev["outputTokens"] >= MIN_TPS_OUTPUT_TOKENS:
            cur["timedOut"] += ev["outputTokens"]
            cur["timedMs"] += ev["durationMs"]
        cur["_models"].add(ev["model"])
        cur["_agents"].add(ev["agent"])

    formatted: List[Dict[str, Any]] = []
    active_block: Optional[Dict[str, Any]] = None
    for b in reversed(blocks):
        start_ms = b["_startMs"]
        end_ms = b["_endMs"]
        is_active = start_ms <= now_ms < end_ms
        elapsed_hr = max(1.0 / 60.0, min(5.0, (min(now_ms, end_ms) - start_ms) / 3_600_000.0))
        remaining_min = max(0, int((end_ms - now_ms) // 60_000)) if is_active else 0
        progress_pct = round(min(100.0, max(0.0, ((now_ms - start_ms) / FIVE_HOURS_MS) * 100.0)), 1) if is_active else 100.0
        item = {
            "id": f"block-{start_ms}",
            "startIso": ts_to_iso(start_ms / 1000.0),
            "endIso": ts_to_iso(end_ms / 1000.0),
            "isActive": is_active,
            "remainingMinutes": remaining_min,
            "progressPct": progress_pct,
            "requests": b["requests"],
            "inputTokens": b["inputTokens"],
            "outputTokens": b["outputTokens"],
            "cacheReadTokens": b["cacheReadTokens"],
            "cacheWriteTokens": b["cacheWriteTokens"],
            "totalTokens": b["totalTokens"],
            "cacheHitRate": compute_cache_hit_rate(b["inputTokens"], b["cacheWriteTokens"], b["cacheReadTokens"]),
            "costUsd": round(b["costUsd"], 6),
            "burnRateTokensPerHour": int(round(b["totalTokens"] / elapsed_hr)),
            "burnRateCostPerHour": round(b["costUsd"] / elapsed_hr, 4),
            "avgEffectiveTps": compute_effective_tps(b["timedOut"], b["timedMs"]),
            "models": sorted(b["_models"]),
            "agents": sorted(b["_agents"]),
        }
        if is_active and active_block is None:
            active_block = item
        formatted.append(item)

    return active_block, formatted[:30]


def _load_codex_quotas(conn: sqlite3.Connection, now_ms: int) -> List[Dict[str, Any]]:
    latest: Optional[Dict[str, Any]] = None
    meta_row = conn.execute(
        "SELECT value FROM meta WHERE key = 'codex_latest_quota_json'"
    ).fetchone()
    if meta_row is not None:
        raw_cached = str(meta_row[0] or "")
        if raw_cached:
            try:
                parsed = json.loads(raw_cached)
                if isinstance(parsed, dict):
                    latest = parsed
            except (ValueError, json.JSONDecodeError):
                latest = None
    else:
        rows = conn.execute(
            "SELECT rate_limit_json FROM scanned_files WHERE agent = 'codex' AND rate_limit_json != ''"
        ).fetchall()
        for (raw_json,) in rows:
            try:
                parsed = json.loads(str(raw_json))
            except (ValueError, json.JSONDecodeError):
                continue
            if not isinstance(parsed, dict):
                continue
            obs = int(parsed.get("observedAtMs") or 0)
            if latest is None or obs > int(latest.get("observedAtMs") or 0):
                latest = parsed

    quotas: List[Dict[str, Any]] = []
    if latest is not None:
        obs_ms = int(latest.get("observedAtMs") or 0)
        age_hours = (now_ms - obs_ms) / 3_600_000.0 if obs_ms > 0 else 999.0
        for slot_key, slot_label in (("primary", "Primary"), ("secondary", "Secondary")):
            slot = latest.get(slot_key)
            if not isinstance(slot, dict) or slot.get("used_percent") is None:
                continue
            used = round(max(0.0, min(100.0, float(slot.get("used_percent") or 0.0))), 1)
            win_min = int(slot.get("window_minutes") or 0)
            resets_ms = _parse_ts_ms(slot.get("resets_at"))
            resets_in_sec = max(0, int((resets_ms - now_ms) // 1000)) if resets_ms else None
            if win_min >= 1440:
                win_label = f"{round(win_min / 1440)}d"
            elif win_min >= 60:
                win_label = f"{round(win_min / 60)}h"
            elif win_min > 0:
                win_label = f"{win_min}m"
            else:
                win_label = slot_label
            quotas.append(
                {
                    "id": f"codex-{slot_key}",
                    "agent": "codex",
                    "agentLabel": "Codex",
                    "windowLabel": win_label,
                    "windowMinutes": win_min,
                    "usedPercent": used,
                    "remainingPercent": round(max(0.0, 100.0 - used), 1),
                    "resetsAtIso": ts_to_iso(resets_ms / 1000.0) if resets_ms else None,
                    "resetsInSeconds": resets_in_sec,
                    "observedAtIso": ts_to_iso(obs_ms / 1000.0) if obs_ms > 0 else None,
                    "stale": bool(age_hours > 6.0 or (resets_ms is not None and resets_ms <= now_ms)),
                    "available": True,
                }
            )
    return quotas


def _build_pricing_catalog(
    observed_models: Iterable[str],
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Optional[Dict[str, Tuple[float, float, float, float, str]]] = None,
) -> List[Dict[str, Any]]:
    names = set(DEFAULT_MODEL_PRICING.keys()) | set(custom_models.keys()) | {m for m in observed_models if m}
    out: List[Dict[str, Any]] = []
    for name in sorted(names):
        if pricing_memo is not None and name in pricing_memo:
            r_in, r_out, r_cr, r_cw, match_kind = pricing_memo[name]
            out.append(
                {
                    "model": name,
                    "input": r_in,
                    "output": r_out,
                    "cacheRead": r_cr,
                    "cacheWrite": r_cw,
                    "matchKind": match_kind,
                    "isCustom": name.lower() in custom_models,
                }
            )
        else:
            rates, match_kind = resolve_model_pricing(name, custom_models)
            out.append(
                {
                    "model": name,
                    "input": rates["input"],
                    "output": rates["output"],
                    "cacheRead": rates["cacheRead"],
                    "cacheWrite": rates["cacheWrite"],
                    "matchKind": match_kind,
                    "isCustom": name.lower() in custom_models,
                }
            )
    return out


def _query_raw_events(
    conn: sqlite3.Connection,
    *,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
    agent: str = "",
    model: str = "",
    workspace: str = "",
    custom_models: Mapping[str, Mapping[str, float]],
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if start_ms is not None:
        clauses.append("ts_ms >= ?")
        params.append(start_ms)
    if end_ms is not None:
        clauses.append("ts_ms < ?")
        params.append(end_ms)
    if agent:
        clauses.append("agent = ?")
        params.append(agent)
    if model:
        clauses.append("model = ?")
        params.append(model)
    if workspace:
        clauses.append("(workspace_id = ? OR workspace_label = ?)")
        params.extend([workspace, workspace])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT id, ts_ms, agent, model, session_id, workspace_id, workspace_label,
               input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
               reasoning_tokens, duration_ms, provider, source_kind, provider_cost_usd
        FROM usage_events
        {where_sql}
        ORDER BY ts_ms DESC
    """
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]] = {}
    out: List[Dict[str, Any]] = []
    for row in conn.execute(sql, params).fetchall():
        mdl = str(row[3])
        cached_rate = pricing_memo.get(mdl)
        if cached_rate is None:
            rates, match_kind = resolve_model_pricing(mdl, custom_models)
            cached_rate = (
                float(rates.get("input", 0.0)),
                float(rates.get("output", 0.0)),
                float(rates.get("cacheRead", 0.0)),
                float(rates.get("cacheWrite", 0.0)),
                match_kind,
            )
            pricing_memo[mdl] = cached_rate
        r_in, r_out, r_cr, r_cw, match_kind = cached_rate
        in_t, out_t, cr_t, cw_t, reas_t, dur_ms = (
            int(row[7]), int(row[8]), int(row[9]), int(row[10]), int(row[11]), int(row[12])
        )
        tot_t = in_t + out_t + cr_t + cw_t
        prov_cost = float(row[15]) if row[15] is not None else None
        if prov_cost is not None and prov_cost > 0.0:
            cost = prov_cost
            p_match = "provider"
        else:
            cost = ((in_t * r_in) + (out_t * r_out) + (cr_t * r_cr) + (cw_t * r_cw)) / 1_000_000.0
            p_match = match_kind
        out.append(
            {
                "id": int(row[0]),
                "tsMs": int(row[1]),
                "agent": str(row[2]),
                "model": mdl,
                "sessionId": str(row[4]),
                "workspaceId": str(row[5]),
                "workspaceLabel": str(row[6]),
                "inputTokens": in_t,
                "outputTokens": out_t,
                "cacheReadTokens": cr_t,
                "cacheWriteTokens": cw_t,
                "reasoningTokens": reas_t,
                "durationMs": dur_ms,
                "effectiveTps": compute_effective_tps(out_t, dur_ms),
                "totalTokens": tot_t,
                "provider": str(row[13]),
                "sourceKind": str(row[14]),
                "costUsd": cost,
                "pricingMatch": p_match,
            }
        )
    return out


def _split_window_hours(
    start_ms: Optional[int],
    end_ms: Optional[int],
) -> Tuple[bool, Optional[int], Optional[int], List[Tuple[Optional[int], Optional[int]]]]:
    """Partition [start_ms, end_ms) into disjoint whole UTC hours [full_start_h, full_end_h)
    plus 0..2 partial edge slices (ordered newest-first for newest-wins label/pricing parity)."""
    if start_ms is None and end_ms is None:
        return True, None, None, []
    if start_ms is not None and end_ms is None:
        fsh = (start_ms + HOUR_MS - 1) // HOUR_MS
        edges: List[Tuple[Optional[int], Optional[int]]] = []
        if start_ms < fsh * HOUR_MS:
            edges.append((start_ms, fsh * HOUR_MS))
        return True, fsh, None, edges
    if start_ms is None and end_ms is not None:
        feh = end_ms // HOUR_MS
        edges = []
        if feh * HOUR_MS < end_ms:
            edges.append((feh * HOUR_MS, end_ms))
        return True, None, feh, edges
    assert start_ms is not None and end_ms is not None
    if start_ms >= end_ms:
        return False, None, None, []
    fsh = (start_ms + HOUR_MS - 1) // HOUR_MS
    feh = end_ms // HOUR_MS
    if fsh >= feh:
        return False, None, None, [(start_ms, end_ms)]
    edges = []
    if feh * HOUR_MS < end_ms:
        edges.append((feh * HOUR_MS, end_ms))
    if start_ms < fsh * HOUR_MS:
        edges.append((start_ms, fsh * HOUR_MS))
    return True, fsh, feh, edges


def _query_rollup_window(
    conn: sqlite3.Connection,
    *,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
    agent: str = "",
    model: str = "",
    workspace: str = "",
    need_sessions: bool = True,
) -> Tuple[List[Tuple[Any, ...]], List[Tuple[int, str, str, str]]]:
    """Query exact rollup rows + distinct session tuples across [start_ms, end_ms).

    Uses usage_hour_rollups + usage_hour_sessions ONLY for whole interior UTC hours
    and raw usage_events ONLY for partial edge slices (100% exact for 24h, custom, DST,
    and arbitrary timestamps). Returns rollup rows ordered newest-first.
    """
    has_whole, fsh, feh, edges = _split_window_hours(start_ms, end_ms)
    right_edge: Optional[Tuple[Optional[int], Optional[int]]] = None
    left_edge: Optional[Tuple[Optional[int], Optional[int]]] = None
    if not has_whole:
        if edges:
            right_edge = edges[0]
    else:
        for es, ee in edges:
            if feh is not None and es is not None and es >= feh * HOUR_MS:
                right_edge = (es, ee)
            else:
                left_edge = (es, ee)

    rollup_rows: List[Tuple[Any, ...]] = []
    session_rows: List[Tuple[int, str, str, str]] = []

    def _run_edge(edge: Tuple[Optional[int], Optional[int]]) -> None:
        es, ee = edge
        clauses: List[str] = []
        params: List[Any] = []
        if es is not None:
            clauses.append("ts_ms >= ?")
            params.append(es)
        if ee is not None:
            clauses.append("ts_ms < ?")
            params.append(ee)
        if agent:
            clauses.append("agent = ?")
            params.append(agent)
        if model:
            clauses.append("model = ?")
            params.append(model)
        if workspace:
            clauses.append("(workspace_id = ? OR workspace_label = ?)")
            params.extend([workspace, workspace])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        erows = conn.execute(
            f"""
            SELECT {_ROLLUP_SELECT_COLS}
            FROM usage_events
            {where_sql}
            GROUP BY 1, 2, 3, 4
            ORDER BY 1 DESC
            """,
            params,
        ).fetchall()
        if not erows:
            return
        rollup_rows.extend(erows)
        if need_sessions:
            srows = conn.execute(
                f"""
                SELECT DISTINCT ts_ms / 3600000, agent, workspace_id, session_id
                FROM usage_events
                {where_sql}
                """,
                params,
            ).fetchall()
            session_rows.extend(srows)

    if right_edge is not None:
        _run_edge(right_edge)

    if has_whole:
        clauses_w: List[str] = []
        params_w: List[Any] = []
        if fsh is not None:
            clauses_w.append("hour_epoch >= ?")
            params_w.append(fsh)
        if feh is not None:
            clauses_w.append("hour_epoch < ?")
            params_w.append(feh)
        if agent:
            clauses_w.append("agent = ?")
            params_w.append(agent)
        if model:
            clauses_w.append("model = ?")
            params_w.append(model)
        if workspace:
            clauses_w.append("(workspace_id = ? OR workspace_label = ?)")
            params_w.extend([workspace, workspace])
        where_w = f"WHERE {' AND '.join(clauses_w)}" if clauses_w else ""
        wrows = conn.execute(
            f"""
            SELECT hour_epoch, agent, model, workspace_id, workspace_label,
                   req_cnt, in_tok, out_tok, cr_tok, cw_tok, reas_tok,
                   timed_out_tok, timed_ms, timed_cnt,
                   prov_cost_usd, priced_in_tok, priced_out_tok, priced_cr_tok, priced_cw_tok
            FROM usage_hour_rollups
            {where_w}
            ORDER BY hour_epoch DESC
            """,
            params_w,
        ).fetchall()
        if wrows:
            rollup_rows.extend(wrows)
            if need_sessions:
                clauses_s: List[str] = []
                params_s: List[Any] = []
                if fsh is not None:
                    clauses_s.append("hour_epoch >= ?")
                    params_s.append(fsh)
                if feh is not None:
                    clauses_s.append("hour_epoch < ?")
                    params_s.append(feh)
                if agent:
                    clauses_s.append("agent = ?")
                    params_s.append(agent)
                if model:
                    clauses_s.append("model = ?")
                    params_s.append(model)
                if workspace:
                    ws_ids = sorted({str(r[3]) for r in wrows})
                    if ws_ids:
                        ph = ",".join("?" for _ in ws_ids)
                        clauses_s.append(f"workspace_id IN ({ph})")
                        params_s.extend(ws_ids)
                where_s = f"WHERE {' AND '.join(clauses_s)}" if clauses_s else ""
                srows = conn.execute(
                    f"""
                    SELECT hour_epoch, agent, workspace_id, session_id
                    FROM usage_hour_sessions
                    {where_s}
                    """,
                    params_s,
                ).fetchall()
                session_rows.extend(srows)

    if left_edge is not None:
        _run_edge(left_edge)

    return rollup_rows, session_rows


def _pricing_lookup(
    model: str,
    custom_models: Mapping[str, Mapping[str, float]],
    memo: Dict[str, Tuple[float, float, float, float, str]],
) -> Tuple[float, float, float, float, str]:
    hit = memo.get(model)
    if hit is not None:
        return hit
    rates, match_kind = resolve_model_pricing(model, custom_models)
    val = (
        float(rates.get("input", 0.0)),
        float(rates.get("output", 0.0)),
        float(rates.get("cacheRead", 0.0)),
        float(rates.get("cacheWrite", 0.0)),
        match_kind,
    )
    memo[model] = val
    return val


def _rollup_row_cost(
    row: Tuple[Any, ...],
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]],
) -> Tuple[float, str]:
    r_in, r_out, r_cr, r_cw, match_kind = _pricing_lookup(str(row[2]), custom_models, pricing_memo)
    prov_cost = float(row[14])
    p_in, p_out, p_cr, p_cw = int(row[15]), int(row[16]), int(row[17]), int(row[18])
    cost = prov_cost + ((p_in * r_in) + (p_out * r_out) + (p_cr * r_cr) + (p_cw * r_cw)) / 1_000_000.0
    pmatch = "provider" if (prov_cost > 0.0 and (p_in + p_out + p_cr + p_cw) == 0) else match_kind
    return cost, pmatch


def _summarize_rollup_totals_only(
    rollup_rows: Sequence[Tuple[Any, ...]],
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]],
) -> Tuple[float, int, int]:
    """Compute (round(cost, 6), total_tokens, total_requests) from rollup rows."""
    cost = 0.0
    tok = 0
    req = 0
    for row in rollup_rows:
        rc, _ = _rollup_row_cost(row, custom_models, pricing_memo)
        cost += rc
        req += int(row[5])
        tok += int(row[6]) + int(row[7]) + int(row[8]) + int(row[9])
    return round(cost, 6), tok, req


def _combined_pricing_match(previous: str, current: str) -> str:
    """Unknown prices must remain visible regardless of event order or rollup tier."""
    if previous == "unknown" or current == "unknown":
        return "unknown"
    # A provider amount may cover only some requests for a model. In that case
    # identify the local rate used to estimate the rest, as in a mixed rollup.
    return current if previous == "provider" else previous


def _aggregate_from_rollups(
    rollup_rows: Sequence[Tuple[Any, ...]],
    session_rows: Sequence[Tuple[int, str, str, str]],
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]],
    *,
    need_trends: bool = False,
    granularity: str = "day",
    trend_start: str = "",
    trend_end: str = "",
    now_dt: Optional[datetime] = None,
    range_key: str = "7d",
    need_workspaces: bool = True,
) -> Tuple[
    Dict[str, Any],
    List[Dict[str, Any]],
    List[Dict[str, Any]],
    List[Dict[str, Any]],
    List[Dict[str, Any]],
]:
    """Single-pass aggregation of summary, optional trends, and model/agent/workspace breakdowns."""
    in_t = out_t = cr_t = cw_t = reas_t = 0
    timed_out = timed_ms = timed_n = 0
    req_total = 0
    cost_total = 0.0
    days: Set[str] = set()

    all_sessions: Set[str] = set()
    agent_sessions: Dict[str, Set[str]] = defaultdict(set)
    ws_sessions: Dict[str, Set[str]] = defaultdict(set)
    for _h, s_ag, s_ws, sid in session_rows:
        all_sessions.add(sid)
        agent_sessions[s_ag].add(sid)
        if need_workspaces:
            ws_sessions[s_ws].add(sid)

    models_map: Dict[str, Dict[str, Any]] = {}
    agents_map: Dict[str, Dict[str, Any]] = {}
    ws_map: Dict[str, Dict[str, Any]] = {}

    buckets: Dict[str, Dict[str, Any]] = {}

    def _empty_bucket(key: str, label: str) -> Dict[str, Any]:
        return {
            "bucket": key,
            "label": label,
            "requests": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "totalTokens": 0,
            "costUsd": 0.0,
            "byAgent": {a: {"tokens": 0, "costUsd": 0.0, "requests": 0} for a in AGENT_ORDER},
        }

    if need_trends:
        if granularity == "hour":
            if range_key == "24h" and now_dt is not None:
                start_h = (now_dt - timedelta(hours=23)).replace(minute=0, second=0, microsecond=0)
                for i in range(24):
                    dt = start_h + timedelta(hours=i)
                    k = dt.strftime("%Y-%m-%d %H:00")
                    buckets[k] = _empty_bucket(k, dt.strftime("%H:00"))
            else:
                for h in range(24):
                    k = f"{trend_start} {h:02d}:00"
                    buckets[k] = _empty_bucket(k, f"{h:02d}:00")
        else:
            try:
                d0 = date.fromisoformat(trend_start)
                d1 = date.fromisoformat(trend_end)
                span = (d1 - d0).days
                if span <= 370:
                    for i in range(span + 1):
                        d = d0 + timedelta(days=i)
                        ds = d.isoformat()
                        buckets[ds] = _empty_bucket(ds, ds[5:])
            except ValueError:
                buckets = {}

    hour_cache = _HOUR_BUCKET_CACHE
    hour_fn = _ms_to_local_day_hour
    if (time.timezone, time.altzone) != _HOUR_BUCKET_TZ:
        hour_fn(0)

    for row in rollup_rows:
        h_ep = row[0]
        ak = row[1]
        mk = row[2]
        wk = row[3]
        w_lbl = row[4]
        r_cnt = row[5]
        r_in = row[6]
        r_out = row[7]
        r_cr = row[8]
        r_cw = row[9]
        r_reas = row[10]
        r_tout = row[11]
        r_tms = row[12]
        r_tcnt = row[13]
        r_tot = r_in + r_out + r_cr + r_cw

        pr = pricing_memo.get(mk)
        if pr is None:
            pr = _pricing_lookup(mk, custom_models, pricing_memo)
        prov_c = row[14]
        p_in, p_out, p_cr, p_cw = row[15], row[16], row[17], row[18]
        row_cost = prov_c + ((p_in * pr[0]) + (p_out * pr[1]) + (p_cr * pr[2]) + (p_cw * pr[3])) / 1_000_000.0
        pmatch = "provider" if (prov_c > 0.0 and (p_in + p_out + p_cr + p_cw) == 0) else pr[4]

        missing = p_in + p_out + p_cr + p_cw if pmatch == "unknown" else 0
        req_total += r_cnt
        in_t += r_in
        out_t += r_out
        cr_t += r_cr
        cw_t += r_cw
        reas_t += r_reas
        timed_out += r_tout
        timed_ms += r_tms
        timed_n += r_tcnt
        cost_total += row_cost

        dh = hour_cache.get(h_ep)
        if dh is None:
            dh = hour_fn(h_ep * HOUR_MS)
        d_str, h_int = dh
        days.add(d_str)

        if need_trends:
            if granularity == "hour":
                bk = f"{d_str} {h_int:02d}:00"
                blbl = f"{h_int:02d}:00"
            else:
                bk = d_str
                blbl = d_str[5:]
            b = buckets.get(bk)
            if b is None:
                b = _empty_bucket(bk, blbl)
                buckets[bk] = b
            b["requests"] += r_cnt
            b["inputTokens"] += r_in
            b["outputTokens"] += r_out
            b["cacheReadTokens"] += r_cr
            b["cacheWriteTokens"] += r_cw
            b["totalTokens"] += r_tot
            b["costUsd"] += row_cost
            if missing:
                b["unpricedTokens"] = b.get("unpricedTokens", 0) + missing
            if ak in b["byAgent"]:
                b["byAgent"][ak]["tokens"] += r_tot
                b["byAgent"][ak]["costUsd"] += row_cost
                b["byAgent"][ak]["requests"] += r_cnt

        mm = models_map.get(mk)
        if mm is None:
            mm = {
                "model": mk,
                "agents": set(),
                "requests": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "timedOut": 0,
                "timedMs": 0,
                "costUsd": 0.0,
                "pricingMatch": pmatch,
            }
            models_map[mk] = mm
        elif pmatch != mm["pricingMatch"]:
            mm["pricingMatch"] = _combined_pricing_match(mm["pricingMatch"], pmatch)
        mm["agents"].add(ak)
        mm["requests"] += r_cnt
        mm["inputTokens"] += r_in
        mm["outputTokens"] += r_out
        mm["cacheReadTokens"] += r_cr
        mm["cacheWriteTokens"] += r_cw
        mm["reasoningTokens"] += r_reas
        mm["totalTokens"] += r_tot
        mm["costUsd"] += row_cost
        mm["timedOut"] += r_tout
        mm["timedMs"] += r_tms

        am = agents_map.get(ak)
        if am is None:
            am = {
                "agent": ak,
                "label": AGENT_LABELS.get(ak, ak),
                "requests": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "timedOut": 0,
                "timedMs": 0,
                "costUsd": 0.0,
                "modelTokens": defaultdict(int),
            }
            agents_map[ak] = am
        am["requests"] += r_cnt
        am["inputTokens"] += r_in
        am["outputTokens"] += r_out
        am["cacheReadTokens"] += r_cr
        am["cacheWriteTokens"] += r_cw
        am["reasoningTokens"] += r_reas
        am["totalTokens"] += r_tot
        am["costUsd"] += row_cost
        am["unpricedTokens"] = am.get("unpricedTokens", 0) + missing
        am["modelTokens"][mk] += r_tot
        am["timedOut"] += r_tout
        am["timedMs"] += r_tms

        if need_workspaces:
            wm = ws_map.get(wk)
            if wm is None:
                wm = {
                    "workspaceId": wk,
                    "workspaceLabel": w_lbl,
                    "requests": 0,
                    "totalTokens": 0,
                    "costUsd": 0.0,
                    "agentTokens": defaultdict(int),
                    "modelTokens": defaultdict(int),
                }
                ws_map[wk] = wm
            wm["requests"] += r_cnt
            wm["totalTokens"] += r_tot
            wm["costUsd"] += row_cost
            wm["unpricedTokens"] = wm.get("unpricedTokens", 0) + missing
            wm["agentTokens"][ak] += r_tot
            wm["modelTokens"][mk] += r_tot

    tot_tokens = in_t + out_t + cr_t + cw_t
    active_days = len(days)
    total_cost_rounded = round(cost_total, 6)
    summary = {
        "totalCostUsd": total_cost_rounded,
        "totalRequests": req_total,
        "inputTokens": in_t,
        "outputTokens": out_t,
        "cacheReadTokens": cr_t,
        "cacheWriteTokens": cw_t,
        "reasoningTokens": reas_t,
        "totalTokens": tot_tokens,
        "cacheHitRate": compute_cache_hit_rate(in_t, cw_t, cr_t),
        "activeSessions": len(all_sessions),
        "activeDays": active_days,
        "avgCostPerDayUsd": round(cost_total / active_days, 6) if active_days > 0 else 0.0,
        "avgTokensPerRequest": int(round(tot_tokens / req_total)) if req_total > 0 else 0,
        "avgEffectiveTps": compute_effective_tps(timed_out, timed_ms),
        "timedRequests": timed_n,
    }

    trends: List[Dict[str, Any]] = []
    if need_trends:
        trends = [buckets[k] for k in sorted(buckets.keys())]
        for b in trends:
            b["costUsd"] = round(b["costUsd"], 6)
            for ag in AGENT_ORDER:
                b["byAgent"][ag]["costUsd"] = round(b["byAgent"][ag]["costUsd"], 6)

    by_model = []
    for mm in models_map.values():
        agents_sorted = sorted(mm["agents"])
        by_model.append(
            {
                "model": mm["model"],
                "agent": agents_sorted[0] if agents_sorted else "unknown",
                "agents": agents_sorted,
                "requests": mm["requests"],
                "inputTokens": mm["inputTokens"],
                "outputTokens": mm["outputTokens"],
                "cacheReadTokens": mm["cacheReadTokens"],
                "cacheWriteTokens": mm["cacheWriteTokens"],
                "reasoningTokens": mm["reasoningTokens"],
                "totalTokens": mm["totalTokens"],
                "cacheHitRate": compute_cache_hit_rate(mm["inputTokens"], mm["cacheWriteTokens"], mm["cacheReadTokens"]),
                "avgEffectiveTps": compute_effective_tps(mm["timedOut"], mm["timedMs"]),
                "costUsd": round(mm["costUsd"], 6),
                "shareCost": round((mm["costUsd"] / total_cost_rounded) * 100.0, 1) if total_cost_rounded > 0 else 0.0,
                "shareTokens": round((mm["totalTokens"] / tot_tokens) * 100.0, 1) if tot_tokens > 0 else 0.0,
                "pricingMatch": mm["pricingMatch"],
            }
        )
    by_model.sort(key=lambda x: (-x["costUsd"], -x["totalTokens"], x["model"]))

    by_agent = []
    for ak in AGENT_ORDER:
        am = agents_map.get(ak)
        if am is None:
            by_agent.append(
                {
                    "agent": ak,
                    "label": AGENT_LABELS.get(ak, ak),
                    "requests": 0,
                    "sessions": 0,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "reasoningTokens": 0,
                    "totalTokens": 0,
                    "cacheHitRate": 0.0,
                    "avgEffectiveTps": None,
                    "costUsd": 0.0,
                    "shareCost": 0.0,
                    "shareTokens": 0.0,
                    "topModel": "",
                }
            )
            continue
        top_model = max(am["modelTokens"].items(), key=lambda kv: kv[1])[0] if am["modelTokens"] else ""
        by_agent.append(
            {
                "agent": ak,
                "label": am["label"],
                "requests": am["requests"],
                "sessions": len(agent_sessions.get(ak, ())),
                "inputTokens": am["inputTokens"],
                "outputTokens": am["outputTokens"],
                "cacheReadTokens": am["cacheReadTokens"],
                "cacheWriteTokens": am["cacheWriteTokens"],
                "reasoningTokens": am["reasoningTokens"],
                "totalTokens": am["totalTokens"],
                "cacheHitRate": compute_cache_hit_rate(am["inputTokens"], am["cacheWriteTokens"], am["cacheReadTokens"]),
                "avgEffectiveTps": compute_effective_tps(am["timedOut"], am["timedMs"]),
                "costUsd": round(am["costUsd"], 6),
                "unpricedTokens": am["unpricedTokens"],
                "shareCost": round((am["costUsd"] / total_cost_rounded) * 100.0, 1) if total_cost_rounded > 0 else 0.0,
                "shareTokens": round((am["totalTokens"] / tot_tokens) * 100.0, 1) if tot_tokens > 0 else 0.0,
                "topModel": top_model,
            }
        )
    by_agent.sort(key=lambda x: (-x["costUsd"], -x["totalTokens"], AGENT_ORDER.index(x["agent"])))

    by_workspace: List[Dict[str, Any]] = []
    if need_workspaces:
        for wm in ws_map.values():
            top_ag = max(wm["agentTokens"].items(), key=lambda kv: kv[1])[0] if wm["agentTokens"] else ""
            top_md = max(wm["modelTokens"].items(), key=lambda kv: kv[1])[0] if wm["modelTokens"] else ""
            by_workspace.append(
                {
                    "workspaceId": wm["workspaceId"],
                    "workspaceLabel": wm["workspaceLabel"],
                    "requests": wm["requests"],
                    "sessions": len(ws_sessions.get(wm["workspaceId"], ())),
                    "totalTokens": wm["totalTokens"],
                    "costUsd": round(wm["costUsd"], 6),
                    "unpricedTokens": wm["unpricedTokens"],
                    "shareCost": round((wm["costUsd"] / total_cost_rounded) * 100.0, 1) if total_cost_rounded > 0 else 0.0,
                    "topAgent": top_ag,
                    "topModel": top_md,
                }
            )
        by_workspace.sort(key=lambda x: (-x["costUsd"], -x["totalTokens"], x["workspaceLabel"]))

    return summary, trends, by_model, by_agent, by_workspace


def _build_5h_blocks_from_rollups(
    rollup_rows: Sequence[Tuple[Any, ...]],
    now_ms: int,
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]],
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Exact 5-hour block builder directly from UTC-hour rollup rows (identical to _build_5h_blocks)."""
    if not rollup_rows:
        return None, []
    # Sort ascending by hour_epoch so block starts match earliest event hour_floor identically
    ordered = sorted(rollup_rows, key=lambda r: int(r[0]))
    blocks: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None

    for row in ordered:
        r_cnt = row[5]
        if r_cnt <= 0:
            continue
        hour_floor = row[0] * HOUR_MS
        if cur is None or hour_floor >= cur["_endMs"]:
            cur = {
                "_startMs": hour_floor,
                "_endMs": hour_floor + FIVE_HOURS_MS,
                "requests": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "costUsd": 0.0,
                "timedOut": 0,
                "timedMs": 0,
                "_models": set(),
                "_agents": set(),
            }
            blocks.append(cur)
        r_in, r_out, r_cr, r_cw, r_reas = row[6], row[7], row[8], row[9], row[10]
        mk = row[2]
        pr = pricing_memo.get(mk)
        if pr is None:
            pr = _pricing_lookup(mk, custom_models, pricing_memo)
        row_cost = row[14] + (
            (row[15] * pr[0]) + (row[16] * pr[1]) + (row[17] * pr[2]) + (row[18] * pr[3])
        ) / 1_000_000.0
        cur["requests"] += r_cnt
        cur["inputTokens"] += r_in
        cur["outputTokens"] += r_out
        cur["cacheReadTokens"] += r_cr
        cur["cacheWriteTokens"] += r_cw
        cur["reasoningTokens"] += r_reas
        cur["totalTokens"] += r_in + r_out + r_cr + r_cw
        cur["costUsd"] += row_cost
        cur["timedOut"] += row[11]
        cur["timedMs"] += row[12]
        cur["_models"].add(mk)
        cur["_agents"].add(row[1])

    formatted: List[Dict[str, Any]] = []
    active_block: Optional[Dict[str, Any]] = None
    for b in reversed(blocks):
        start_ms = b["_startMs"]
        end_ms = b["_endMs"]
        is_active = start_ms <= now_ms < end_ms
        elapsed_hr = max(1.0 / 60.0, min(5.0, (min(now_ms, end_ms) - start_ms) / 3_600_000.0))
        remaining_min = max(0, int((end_ms - now_ms) // 60_000)) if is_active else 0
        progress_pct = round(min(100.0, max(0.0, ((now_ms - start_ms) / FIVE_HOURS_MS) * 100.0)), 1) if is_active else 100.0
        item = {
            "id": f"block-{start_ms}",
            "startIso": ts_to_iso(start_ms / 1000.0),
            "endIso": ts_to_iso(end_ms / 1000.0),
            "isActive": is_active,
            "remainingMinutes": remaining_min,
            "progressPct": progress_pct,
            "requests": b["requests"],
            "inputTokens": b["inputTokens"],
            "outputTokens": b["outputTokens"],
            "cacheReadTokens": b["cacheReadTokens"],
            "cacheWriteTokens": b["cacheWriteTokens"],
            "totalTokens": b["totalTokens"],
            "cacheHitRate": compute_cache_hit_rate(b["inputTokens"], b["cacheWriteTokens"], b["cacheReadTokens"]),
            "costUsd": round(b["costUsd"], 6),
            "burnRateTokensPerHour": int(round(b["totalTokens"] / elapsed_hr)),
            "burnRateCostPerHour": round(b["costUsd"] / elapsed_hr, 4),
            "avgEffectiveTps": compute_effective_tps(b["timedOut"], b["timedMs"]),
            "models": sorted(b["_models"]),
            "agents": sorted(b["_agents"]),
        }
        if is_active and active_block is None:
            active_block = item
        formatted.append(item)

    return active_block, formatted[:30]


_HEATMAP_DATES_CACHE: Dict[date, Tuple[str, ...]] = {}


def _heatmap_53w_dates(today_date: date) -> Tuple[str, ...]:
    hit = _HEATMAP_DATES_CACHE.get(today_date)
    if hit is not None:
        return hit
    days_since_sun = (today_date.weekday() + 1) % 7
    start_day = today_date - timedelta(days=52 * 7 + days_since_sun)
    one_day = timedelta(days=1)
    dates: List[str] = []
    cur = start_day
    while cur <= today_date:
        dates.append(cur.isoformat())
        cur += one_day
    res = tuple(dates)
    if len(_HEATMAP_DATES_CACHE) > 32:
        _HEATMAP_DATES_CACHE.clear()
    _HEATMAP_DATES_CACHE[today_date] = res
    return res


def _build_heatmap_53w_from_rollups(
    rollup_rows: Sequence[Tuple[Any, ...]],
    today_date: date,
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]],
) -> List[Dict[str, Any]]:
    by_day: Dict[str, Dict[str, Any]] = {
        ds: {
            "date": ds,
            "requests": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "totalTokens": 0,
            "costUsd": 0.0,
            "cacheHitRate": 0.0,
        }
        for ds in _heatmap_53w_dates(today_date)
    }

    hour_cache = _HOUR_BUCKET_CACHE
    hour_fn = _ms_to_local_day_hour
    if (time.timezone, time.altzone) != _HOUR_BUCKET_TZ:
        hour_fn(0)
    for row in rollup_rows:
        h_ep = row[0]
        dh = hour_cache.get(h_ep)
        if dh is None:
            dh = hour_fn(h_ep * HOUR_MS)
        cell = by_day.get(dh[0])
        if cell is None:
            continue
        mdl = row[2]
        pr = pricing_memo.get(mdl)
        if pr is None:
            pr = _pricing_lookup(str(mdl), custom_models, pricing_memo)
        r_in, r_out, r_cr, r_cw = row[6], row[7], row[8], row[9]
        row_cost = row[14] + (
            (row[15] * pr[0]) + (row[16] * pr[1]) + (row[17] * pr[2]) + (row[18] * pr[3])
        ) / 1_000_000.0
        cell["requests"] += row[5]
        cell["inputTokens"] += r_in
        cell["outputTokens"] += r_out
        cell["cacheReadTokens"] += r_cr
        cell["cacheWriteTokens"] += r_cw
        cell["totalTokens"] += r_in + r_out + r_cr + r_cw
        cell["costUsd"] += row_cost

    out: List[Dict[str, Any]] = list(by_day.values())
    for c in out:
        c["costUsd"] = round(c["costUsd"], 6)
        in_v = c["inputTokens"]
        cw_v = c["cacheWriteTokens"]
        cr_v = c["cacheReadTokens"]
        denom = in_v + cw_v + cr_v
        c["cacheHitRate"] = round((cr_v / denom) * 100.0, 2) if denom > 0 else 0.0
    return out


def _query_heatmap_53w_compact(
    conn: sqlite3.Connection,
    *,
    hm_start_ms: int,
    agent: str = "",
    model: str = "",
    workspace: str = "",
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]],
    today_date: date,
) -> List[Dict[str, Any]]:
    """Fast 53-week heatmap querying only (hour_epoch, model) aggregates from rollups + optional partial left edge."""
    by_day: Dict[str, Dict[str, Any]] = {
        ds: {
            "date": ds,
            "requests": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "totalTokens": 0,
            "costUsd": 0.0,
            "cacheHitRate": 0.0,
        }
        for ds in _heatmap_53w_dates(today_date)
    }
    fsh = (hm_start_ms + HOUR_MS - 1) // HOUR_MS
    clauses: List[str] = ["hour_epoch >= ?"]
    params: List[Any] = [fsh]
    if agent:
        clauses.append("agent = ?")
        params.append(agent)
    if model:
        clauses.append("model = ?")
        params.append(model)
    if workspace:
        clauses.append("(workspace_id = ? OR workspace_label = ?)")
        params.extend([workspace, workspace])

    rows = list(
        conn.execute(
            f"""
            SELECT hour_epoch, model, req_cnt, in_tok, out_tok, cr_tok, cw_tok,
                   prov_cost_usd, priced_in_tok, priced_out_tok, priced_cr_tok, priced_cw_tok
            FROM usage_hour_rollups
            WHERE {' AND '.join(clauses)}
            """,
            params,
        ).fetchall()
    )
    if hm_start_ms < fsh * HOUR_MS:
        e_clauses = ["ts_ms >= ?", "ts_ms < ?"]
        e_params: List[Any] = [hm_start_ms, fsh * HOUR_MS]
        if agent:
            e_clauses.append("agent = ?")
            e_params.append(agent)
        if model:
            e_clauses.append("model = ?")
            e_params.append(model)
        if workspace:
            e_clauses.append("(workspace_id = ? OR workspace_label = ?)")
            e_params.extend([workspace, workspace])
        rows.extend(
            conn.execute(
                f"""
                SELECT ts_ms / 3600000, model, COUNT(*),
                       SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens), SUM(cache_write_tokens),
                       SUM(CASE WHEN provider_cost_usd > 0 THEN provider_cost_usd ELSE 0.0 END),
                       SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE input_tokens END),
                       SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE output_tokens END),
                       SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE cache_read_tokens END),
                       SUM(CASE WHEN provider_cost_usd > 0 THEN 0 ELSE cache_write_tokens END)
                FROM usage_events
                WHERE {' AND '.join(e_clauses)}
                GROUP BY 1, 2
                """,
                e_params,
            ).fetchall()
        )

    hour_cache = _HOUR_BUCKET_CACHE
    hour_fn = _ms_to_local_day_hour
    if (time.timezone, time.altzone) != _HOUR_BUCKET_TZ:
        hour_fn(0)
    for h_ep, mdl, r_cnt, r_in, r_out, r_cr, r_cw, prov_c, p_in, p_out, p_cr, p_cw in rows:
        dh = hour_cache.get(h_ep)
        if dh is None:
            dh = hour_fn(h_ep * HOUR_MS)
        cell = by_day.get(dh[0])
        if cell is None:
            continue
        pr = pricing_memo.get(mdl)
        if pr is None:
            pr = _pricing_lookup(str(mdl), custom_models, pricing_memo)
        row_cost = prov_c + ((p_in * pr[0]) + (p_out * pr[1]) + (p_cr * pr[2]) + (p_cw * pr[3])) / 1_000_000.0
        cell["requests"] += r_cnt
        cell["inputTokens"] += r_in
        cell["outputTokens"] += r_out
        cell["cacheReadTokens"] += r_cr
        cell["cacheWriteTokens"] += r_cw
        cell["totalTokens"] += r_in + r_out + r_cr + r_cw
        cell["costUsd"] += row_cost

    out: List[Dict[str, Any]] = list(by_day.values())
    for c in out:
        c["costUsd"] = round(c["costUsd"], 6)
        in_v = c["inputTokens"]
        cw_v = c["cacheWriteTokens"]
        cr_v = c["cacheReadTokens"]
        denom = in_v + cw_v + cr_v
        c["cacheHitRate"] = round((cr_v / denom) * 100.0, 2) if denom > 0 else 0.0
    return out


def _query_and_aggregate_summary_3tier_fast(
    conn: sqlite3.Connection,
    h_30d: int,
    h_7d: int,
    h_today: int,
    today: date,
    now_ms: int,
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]],
) -> Tuple[
    Dict[str, Any], Dict[str, Any], Dict[str, Any],
    List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]],
    List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]],
    List[Dict[str, Any]], Optional[Dict[str, Any]], int,
]:
    """Ultra-fast SQL-pushed 3-tier summary: collapses workspace_id in SQL, collapses days 8..30 to
    (agent, model), and computes distinct sessions directly in SQL (5 rows instead of 1,356!)."""
    # 1. Distinct sessions directly in SQL (total + per-agent across 3 tiers -> ~5 rows total!)
    tot_sess_row = conn.execute(
        """
        SELECT
            COUNT(DISTINCT CASE WHEN hour_epoch >= ? THEN session_id END),
            COUNT(DISTINCT CASE WHEN hour_epoch >= ? THEN session_id END),
            COUNT(DISTINCT session_id)
        FROM usage_hour_sessions
        WHERE hour_epoch >= ?
        """,
        (h_today, h_7d, h_30d),
    ).fetchone()
    tot_sess_today = int(tot_sess_row[0] or 0)
    tot_sess_7d = int(tot_sess_row[1] or 0)
    tot_sess_30d = int(tot_sess_row[2] or 0)

    ag_sess_today: Dict[str, int] = {}
    ag_sess_7d: Dict[str, int] = {}
    ag_sess_30d: Dict[str, int] = {}
    for ag_s, c_t, c_7, c_30 in conn.execute(
        """
        SELECT
            agent,
            COUNT(DISTINCT CASE WHEN hour_epoch >= ? THEN session_id END),
            COUNT(DISTINCT CASE WHEN hour_epoch >= ? THEN session_id END),
            COUNT(DISTINCT session_id)
        FROM usage_hour_sessions
        WHERE hour_epoch >= ?
        GROUP BY agent
        """,
        (h_today, h_7d, h_30d),
    ).fetchall():
        ag_sess_today[ag_s] = int(c_t or 0)
        ag_sess_7d[ag_s] = int(c_7 or 0)
        ag_sess_30d[ag_s] = int(c_30 or 0)

    # 2. Last 7d directly from usage_hour_rollups PK index in reverse (zero temp B-tree sort!)
    rows_7d = conn.execute(
        """
        SELECT hour_epoch, agent, model,
               req_cnt, in_tok, out_tok, cr_tok, cw_tok, reas_tok,
               timed_out_tok, timed_ms, timed_cnt,
               prov_cost_usd, priced_in_tok, priced_out_tok, priced_cr_tok, priced_cw_tok
        FROM usage_hour_rollups
        WHERE hour_epoch >= ?
        ORDER BY hour_epoch DESC
        """,
        (h_7d,),
    ).fetchall()

    # 3. Days 8..30 collapsed to (agent, model) (~25 rows!) + distinct hours for exact activeDays
    rows_older = conn.execute(
        """
        SELECT agent, model,
               SUM(req_cnt), SUM(in_tok), SUM(out_tok), SUM(cr_tok), SUM(cw_tok), SUM(reas_tok),
               SUM(timed_out_tok), SUM(timed_ms), SUM(timed_cnt),
               SUM(prov_cost_usd), SUM(priced_in_tok), SUM(priced_out_tok), SUM(priced_cr_tok), SUM(priced_cw_tok)
        FROM usage_hour_rollups
        WHERE hour_epoch >= ? AND hour_epoch < ?
        GROUP BY agent, model
        """,
        (h_30d, h_7d),
    ).fetchall()
    older_hours = conn.execute(
        "SELECT DISTINCT hour_epoch FROM usage_hour_rollups WHERE hour_epoch >= ? AND hour_epoch < ?",
        (h_30d, h_7d),
    ).fetchall()

    def _new_tier() -> Dict[str, Any]:
        return {
            "req": 0, "in": 0, "out": 0, "cr": 0, "cw": 0, "reas": 0,
            "tout": 0, "tms": 0, "tcnt": 0, "cost": 0.0,
            "days": set(), "models": {}, "agents": {},
        }

    t_today = _new_tier()
    t_7d_only = _new_tier()
    t_30d_only = _new_tier()

    d7_start = today - timedelta(days=6)
    daily7_map: Dict[str, Dict[str, Any]] = {}
    for i in range(7):
        ds = (d7_start + timedelta(days=i)).isoformat()
        daily7_map[ds] = {"date": ds, "label": ds[5:], "tokens": 0, "costUsd": 0.0, "requests": 0}

    hour_cache = _HOUR_BUCKET_CACHE
    hour_fn = _ms_to_local_day_hour
    if (time.timezone, time.altzone) != _HOUR_BUCKET_TZ:
        hour_fn(0)

    def _accum_tier(
        t: Dict[str, Any],
        ak: str,
        mk: str,
        r_cnt: int,
        r_in: int,
        r_out: int,
        r_cr: int,
        r_cw: int,
        r_reas: int,
        r_tout: int,
        r_tms: int,
        r_tcnt: int,
        prov_c: float,
        p_in: int,
        p_out: int,
        p_cr: int,
        p_cw: int,
    ) -> Tuple[int, float]:
        r_tot = r_in + r_out + r_cr + r_cw
        pr = pricing_memo.get(mk)
        if pr is None:
            pr = _pricing_lookup(mk, custom_models, pricing_memo)
        row_cost = prov_c + ((p_in * pr[0]) + (p_out * pr[1]) + (p_cr * pr[2]) + (p_cw * pr[3])) / 1_000_000.0
        pmatch = "provider" if (prov_c > 0.0 and (p_in + p_out + p_cr + p_cw) == 0) else pr[4]
        t["req"] += r_cnt
        t["in"] += r_in
        t["out"] += r_out
        t["cr"] += r_cr
        t["cw"] += r_cw
        t["reas"] += r_reas
        t["tout"] += r_tout
        t["tms"] += r_tms
        t["tcnt"] += r_tcnt
        t["cost"] += row_cost
        mm = t["models"].get(mk)
        if mm is None:
            mm = [set(), 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.0, pmatch]
            t["models"][mk] = mm
        elif mm[11] != pmatch:
            mm[11] = _combined_pricing_match(mm[11], pmatch)
        mm[0].add(ak)
        mm[1] += r_cnt; mm[2] += r_in; mm[3] += r_out; mm[4] += r_cr; mm[5] += r_cw
        mm[6] += r_reas; mm[7] += r_tot; mm[8] += r_tout; mm[9] += r_tms; mm[10] += row_cost
        am = t["agents"].get(ak)
        if am is None:
            am = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0.0, defaultdict(int)]
            t["agents"][ak] = am
        am[0] += r_cnt; am[1] += r_in; am[2] += r_out; am[3] += r_cr; am[4] += r_cw
        am[5] += r_reas; am[6] += r_tot; am[7] += r_tout; am[8] += r_tms; am[9] += row_cost
        am[10][mk] += r_tot
        return r_tot, row_cost

    # Accumulate 7d (ordered hour_epoch DESC) & build 5h blocks in reverse (ascending hour_epoch)!
    for row in rows_7d:
        h_ep = row[0]
        dh = hour_cache.get(h_ep)
        if dh is None:
            dh = hour_fn(h_ep * HOUR_MS)
        d_str = dh[0]
        target = t_today if h_ep >= h_today else t_7d_only
        r_tot, row_cost = _accum_tier(
            target, row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8],
            row[9], row[10], row[11], row[12], row[13], row[14], row[15], row[16],
        )
        target["days"].add(d_str)
        db = daily7_map.get(d_str)
        if db is None:
            db = {"date": d_str, "label": d_str[5:], "tokens": 0, "costUsd": 0.0, "requests": 0}
            daily7_map[d_str] = db
        db["requests"] += row[3]
        db["tokens"] += r_tot
        db["costUsd"] += row_cost

    for row in rows_older:
        _accum_tier(
            t_30d_only, row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7],
            row[8], row[9], row[10], row[11], row[12], row[13], row[14], row[15],
        )
    for (h_ep,) in older_hours:
        dh = hour_cache.get(h_ep)
        if dh is None:
            dh = hour_fn(h_ep * HOUR_MS)
        t_30d_only["days"].add(dh[0])

    # Build 5h blocks directly from reversed(rows_7d) (already sorted hour_epoch ASC!)
    blocks_raw: List[Dict[str, Any]] = []
    cur_b: Optional[Dict[str, Any]] = None
    for row in reversed(rows_7d):
        r_cnt = row[3]
        if r_cnt <= 0:
            continue
        hour_floor = row[0] * HOUR_MS
        if cur_b is None or hour_floor >= cur_b["_endMs"]:
            cur_b = {
                "_startMs": hour_floor, "_endMs": hour_floor + FIVE_HOURS_MS,
                "requests": 0, "inputTokens": 0, "outputTokens": 0,
                "cacheReadTokens": 0, "cacheWriteTokens": 0, "reasoningTokens": 0,
                "totalTokens": 0, "costUsd": 0.0, "timedOut": 0, "timedMs": 0,
                "_models": set(), "_agents": set(),
            }
            blocks_raw.append(cur_b)
        pr = pricing_memo[row[2]]
        rc = row[12] + ((row[13] * pr[0]) + (row[14] * pr[1]) + (row[15] * pr[2]) + (row[16] * pr[3])) / 1_000_000.0
        cur_b["requests"] += r_cnt
        cur_b["inputTokens"] += row[4]
        cur_b["outputTokens"] += row[5]
        cur_b["cacheReadTokens"] += row[6]
        cur_b["cacheWriteTokens"] += row[7]
        cur_b["reasoningTokens"] += row[8]
        cur_b["totalTokens"] += row[4] + row[5] + row[6] + row[7]
        cur_b["costUsd"] += rc
        cur_b["timedOut"] += row[9]
        cur_b["timedMs"] += row[10]
        cur_b["_models"].add(row[2])
        cur_b["_agents"].add(row[1])

    active_block: Optional[Dict[str, Any]] = None
    blocks_count = min(30, len(blocks_raw))
    for b in reversed(blocks_raw):
        start_ms_b = b["_startMs"]
        end_ms_b = b["_endMs"]
        if start_ms_b <= now_ms < end_ms_b:
            elapsed_hr = max(1.0 / 60.0, min(5.0, (min(now_ms, end_ms_b) - start_ms_b) / 3_600_000.0))
            remaining_min = max(0, int((end_ms_b - now_ms) // 60_000))
            progress_pct = round(min(100.0, max(0.0, ((now_ms - start_ms_b) / FIVE_HOURS_MS) * 100.0)), 1)
            active_block = {
                "id": f"block-{start_ms_b}",
                "startIso": ts_to_iso(start_ms_b / 1000.0),
                "endIso": ts_to_iso(end_ms_b / 1000.0),
                "isActive": True,
                "remainingMinutes": remaining_min,
                "progressPct": progress_pct,
                "requests": b["requests"],
                "inputTokens": b["inputTokens"],
                "outputTokens": b["outputTokens"],
                "cacheReadTokens": b["cacheReadTokens"],
                "cacheWriteTokens": b["cacheWriteTokens"],
                "totalTokens": b["totalTokens"],
                "cacheHitRate": compute_cache_hit_rate(b["inputTokens"], b["cacheWriteTokens"], b["cacheReadTokens"]),
                "costUsd": round(b["costUsd"], 6),
                "burnRateTokensPerHour": int(round(b["totalTokens"] / elapsed_hr)),
                "burnRateCostPerHour": round(b["costUsd"] / elapsed_hr, 4),
                "avgEffectiveTps": compute_effective_tps(b["timedOut"], b["timedMs"]),
                "models": sorted(b["_models"]),
                "agents": sorted(b["_agents"]),
            }
            break

    def _merge_and_format(
        slice_tiers: Sequence[Dict[str, Any]],
        tot_sess: int,
        ag_sess_map: Mapping[str, int],
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
        req = in_t = out_t = cr_t = cw_t = reas_t = tout = tms = tcnt = 0
        cost = 0.0
        days_u: Set[str] = set()
        m_merged: Dict[str, List[Any]] = {}
        a_merged: Dict[str, List[Any]] = {}
        for st in slice_tiers:
            req += st["req"]; in_t += st["in"]; out_t += st["out"]; cr_t += st["cr"]
            cw_t += st["cw"]; reas_t += st["reas"]; tout += st["tout"]; tms += st["tms"]
            tcnt += st["tcnt"]; cost += st["cost"]
            days_u |= st["days"]
            for mk_i, mv in st["models"].items():
                dst = m_merged.get(mk_i)
                if dst is None:
                    m_merged[mk_i] = [set(mv[0]), mv[1], mv[2], mv[3], mv[4], mv[5], mv[6], mv[7], mv[8], mv[9], mv[10], mv[11]]
                else:
                    dst[0] |= mv[0]
                    dst[11] = _combined_pricing_match(dst[11], mv[11])
                    dst[1] += mv[1]; dst[2] += mv[2]; dst[3] += mv[3]; dst[4] += mv[4]; dst[5] += mv[5]
                    dst[6] += mv[6]; dst[7] += mv[7]; dst[8] += mv[8]; dst[9] += mv[9]; dst[10] += mv[10]
            for ak_i, av in st["agents"].items():
                dst_a = a_merged.get(ak_i)
                if dst_a is None:
                    a_merged[ak_i] = [av[0], av[1], av[2], av[3], av[4], av[5], av[6], av[7], av[8], av[9], defaultdict(int, av[10])]
                else:
                    dst_a[0] += av[0]; dst_a[1] += av[1]; dst_a[2] += av[2]; dst_a[3] += av[3]; dst_a[4] += av[4]
                    dst_a[5] += av[5]; dst_a[6] += av[6]; dst_a[7] += av[7]; dst_a[8] += av[8]; dst_a[9] += av[9]
                    for m_k, m_v in av[10].items():
                        dst_a[10][m_k] += m_v

        tot_tok = in_t + out_t + cr_t + cw_t
        active_days = len(days_u)
        total_cost_r = round(cost, 6)
        summ = {
            "totalCostUsd": total_cost_r,
            "totalRequests": req,
            "inputTokens": in_t,
            "outputTokens": out_t,
            "cacheReadTokens": cr_t,
            "cacheWriteTokens": cw_t,
            "reasoningTokens": reas_t,
            "totalTokens": tot_tok,
            "cacheHitRate": compute_cache_hit_rate(in_t, cw_t, cr_t),
            "activeSessions": tot_sess,
            "activeDays": active_days,
            "avgCostPerDayUsd": round(cost / active_days, 6) if active_days > 0 else 0.0,
            "avgTokensPerRequest": int(round(tot_tok / req)) if req > 0 else 0,
            "avgEffectiveTps": compute_effective_tps(tout, tms),
            "timedRequests": tcnt,
        }
        by_m = []
        for mk_i, mv in m_merged.items():
            ags = sorted(mv[0])
            by_m.append(
                {
                    "model": mk_i,
                    "agent": ags[0] if ags else "unknown",
                    "agents": ags,
                    "requests": mv[1],
                    "inputTokens": mv[2],
                    "outputTokens": mv[3],
                    "cacheReadTokens": mv[4],
                    "cacheWriteTokens": mv[5],
                    "reasoningTokens": mv[6],
                    "totalTokens": mv[7],
                    "cacheHitRate": compute_cache_hit_rate(mv[2], mv[5], mv[4]),
                    "avgEffectiveTps": compute_effective_tps(mv[8], mv[9]),
                    "costUsd": round(mv[10], 6),
                    "shareCost": round((mv[10] / total_cost_r) * 100.0, 1) if total_cost_r > 0 else 0.0,
                    "shareTokens": round((mv[7] / tot_tok) * 100.0, 1) if tot_tok > 0 else 0.0,
                    "pricingMatch": mv[11],
                }
            )
        by_m.sort(key=lambda x: (-x["costUsd"], -x["totalTokens"], x["model"]))

        by_a = []
        for ak_i in AGENT_ORDER:
            av = a_merged.get(ak_i)
            if av is None:
                by_a.append(
                    {
                        "agent": ak_i,
                        "label": AGENT_LABELS.get(ak_i, ak_i),
                        "requests": 0,
                        "sessions": 0,
                        "inputTokens": 0,
                        "outputTokens": 0,
                        "cacheReadTokens": 0,
                        "cacheWriteTokens": 0,
                        "reasoningTokens": 0,
                        "totalTokens": 0,
                        "cacheHitRate": 0.0,
                        "avgEffectiveTps": None,
                        "costUsd": 0.0,
                        "shareCost": 0.0,
                        "shareTokens": 0.0,
                        "topModel": "",
                    }
                )
                continue
            top_m = max(av[10].items(), key=lambda kv: kv[1])[0] if av[10] else ""
            by_a.append(
                {
                    "agent": ak_i,
                    "label": AGENT_LABELS.get(ak_i, ak_i),
                    "requests": av[0],
                    "sessions": ag_sess_map.get(ak_i, 0),
                    "inputTokens": av[1],
                    "outputTokens": av[2],
                    "cacheReadTokens": av[3],
                    "cacheWriteTokens": av[4],
                    "reasoningTokens": av[5],
                    "totalTokens": av[6],
                    "cacheHitRate": compute_cache_hit_rate(av[1], av[4], av[3]),
                    "avgEffectiveTps": compute_effective_tps(av[7], av[8]),
                    "costUsd": round(av[9], 6),
                    "shareCost": round((av[9] / total_cost_r) * 100.0, 1) if total_cost_r > 0 else 0.0,
                    "shareTokens": round((av[6] / tot_tok) * 100.0, 1) if tot_tok > 0 else 0.0,
                    "topModel": top_m,
                }
            )
        by_a.sort(key=lambda x: (-x["costUsd"], -x["totalTokens"], AGENT_ORDER.index(x["agent"])))
        return summ, by_m, by_a

    sum_today, models_today, agents_today = _merge_and_format((t_today,), tot_sess_today, ag_sess_today)
    sum_7d, models_7d, agents_7d = _merge_and_format((t_today, t_7d_only), tot_sess_7d, ag_sess_7d)
    sum_30d, models_30d, agents_30d = _merge_and_format((t_today, t_7d_only, t_30d_only), tot_sess_30d, ag_sess_30d)
    daily7 = [daily7_map[k] for k in sorted(daily7_map.keys())]
    for d in daily7:
        d["costUsd"] = round(d["costUsd"], 6)
    return (
        sum_today, sum_7d, sum_30d,
        models_today, models_7d, models_30d,
        agents_today, agents_7d, agents_30d,
        daily7, active_block, blocks_count,
    )


def _query_logs_page(
    conn: sqlite3.Connection,
    *,
    start_ms: Optional[int],
    end_ms: Optional[int],
    agent: str,
    model: str,
    workspace: str,
    limit: int,
    offset: int,
    custom_models: Mapping[str, Mapping[str, float]],
    pricing_memo: Dict[str, Tuple[float, float, float, float, str]],
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if start_ms is not None:
        clauses.append("ts_ms >= ?")
        params.append(start_ms)
    if end_ms is not None:
        clauses.append("ts_ms < ?")
        params.append(end_ms)
    if agent:
        clauses.append("agent = ?")
        params.append(agent)
    if model:
        clauses.append("model = ?")
        params.append(model)
    if workspace:
        clauses.append("(workspace_id = ? OR workspace_label = ?)")
        params.extend([workspace, workspace])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.extend([limit, offset])
    sql = f"""
        SELECT id, ts_ms, agent, model, session_id, workspace_id, workspace_label,
               input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
               reasoning_tokens, duration_ms, source_kind, provider_cost_usd
        FROM usage_events
        {where_sql}
        ORDER BY ts_ms DESC, id DESC
        LIMIT ? OFFSET ?
    """
    items: List[Dict[str, Any]] = []
    for row in conn.execute(sql, params).fetchall():
        mdl = str(row[3])
        r_in, r_out, r_cr, r_cw, match_kind = _pricing_lookup(mdl, custom_models, pricing_memo)
        in_t, out_t, cr_t, cw_t, reas_t, dur_ms = (
            int(row[7]), int(row[8]), int(row[9]), int(row[10]), int(row[11]), int(row[12])
        )
        tot_t = in_t + out_t + cr_t + cw_t
        prov_cost = float(row[14]) if row[14] is not None else None
        if prov_cost is not None and prov_cost > 0.0:
            cost = prov_cost
            p_match = "provider"
        else:
            cost = ((in_t * r_in) + (out_t * r_out) + (cr_t * r_cr) + (cw_t * r_cw)) / 1_000_000.0
            p_match = match_kind
        ts_v = int(row[1])
        ag_s = str(row[2])
        items.append(
            {
                "id": int(row[0]),
                "tsIso": ts_to_iso(ts_v / 1000.0),
                "tsMs": ts_v,
                "agent": ag_s,
                "agentLabel": AGENT_LABELS.get(ag_s, ag_s),
                "model": mdl,
                "sessionId": str(row[4]),
                "workspaceId": str(row[5]),
                "workspaceLabel": str(row[6]),
                "inputTokens": in_t,
                "outputTokens": out_t,
                "cacheReadTokens": cr_t,
                "cacheWriteTokens": cw_t,
                "reasoningTokens": reas_t,
                "durationMs": dur_ms,
                "effectiveTps": compute_effective_tps(out_t, dur_ms),
                "totalTokens": tot_t,
                "cacheHitRate": compute_cache_hit_rate(in_t, cw_t, cr_t),
                "costUsd": round(cost, 6),
                "sourceKind": str(row[13]),
                "pricingMatch": p_match,
            }
        )
    return items


def _query_heatmap_53w_direct(
    conn: sqlite3.Connection,
    *,
    hm_start_ms: int,
    agent: str = "",
    model: str = "",
    workspace: str = "",
    custom_models: Mapping[str, Mapping[str, float]],
    today_date: date,
) -> List[Dict[str, Any]]:
    """Aggregate 53-week daily heatmap directly from usage_hour_rollups + partial left edge."""
    hm_rollups, _ = _query_rollup_window(
        conn,
        start_ms=hm_start_ms,
        end_ms=None,
        agent=agent,
        model=model,
        workspace=workspace,
        need_sessions=False,
    )
    return _build_heatmap_53w_from_rollups(hm_rollups, today_date, custom_models, {})


def _aggregate_summary(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    in_t = out_t = cr_t = cw_t = reas_t = 0
    timed_out = timed_ms = timed_n = 0
    cost = 0.0
    sessions = set()
    days = set()
    for ev in events:
        in_t += ev["inputTokens"]
        out_t += ev["outputTokens"]
        cr_t += ev["cacheReadTokens"]
        cw_t += ev["cacheWriteTokens"]
        reas_t += ev["reasoningTokens"]
        cost += ev["costUsd"]
        sessions.add(ev["sessionId"])
        d_str, _ = _ms_to_local_day_hour(ev["tsMs"])
        days.add(d_str)
        if ev["durationMs"] >= MIN_VALID_TURN_MS and ev["outputTokens"] >= MIN_TPS_OUTPUT_TOKENS:
            timed_out += ev["outputTokens"]
            timed_ms += ev["durationMs"]
            timed_n += 1
    tot = in_t + out_t + cr_t + cw_t
    req = len(events)
    active_days = len(days)
    return {
        "totalCostUsd": round(cost, 6),
        "totalRequests": req,
        "inputTokens": in_t,
        "outputTokens": out_t,
        "cacheReadTokens": cr_t,
        "cacheWriteTokens": cw_t,
        "reasoningTokens": reas_t,
        "totalTokens": tot,
        "cacheHitRate": compute_cache_hit_rate(in_t, cw_t, cr_t),
        "activeSessions": len(sessions),
        "activeDays": active_days,
        "avgCostPerDayUsd": round(cost / active_days, 6) if active_days > 0 else 0.0,
        "avgTokensPerRequest": int(round(tot / req)) if req > 0 else 0,
        "avgEffectiveTps": compute_effective_tps(timed_out, timed_ms),
        "timedRequests": timed_n,
    }


def _build_trends(
    events: Sequence[Dict[str, Any]],
    granularity: str,
    start_date: str,
    end_date: str,
    now_dt: datetime,
    range_key: str,
) -> List[Dict[str, Any]]:
    buckets: Dict[str, Dict[str, Any]] = {}

    def _empty_bucket(key: str, label: str) -> Dict[str, Any]:
        return {
            "bucket": key,
            "label": label,
            "requests": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "totalTokens": 0,
            "costUsd": 0.0,
            "byAgent": {a: {"tokens": 0, "costUsd": 0.0, "requests": 0} for a in AGENT_ORDER},
        }

    if granularity == "hour":
        if range_key == "24h":
            start_h = (now_dt - timedelta(hours=23)).replace(minute=0, second=0, microsecond=0)
            for i in range(24):
                dt = start_h + timedelta(hours=i)
                k = dt.strftime("%Y-%m-%d %H:00")
                buckets[k] = _empty_bucket(k, dt.strftime("%H:00"))
        else:
            for h in range(24):
                k = f"{start_date} {h:02d}:00"
                buckets[k] = _empty_bucket(k, f"{h:02d}:00")
    else:
        try:
            d0 = date.fromisoformat(start_date)
            d1 = date.fromisoformat(end_date)
            span = (d1 - d0).days
            if span <= 370:
                for i in range(span + 1):
                    d = d0 + timedelta(days=i)
                    ds = d.isoformat()
                    buckets[ds] = _empty_bucket(ds, ds[5:])
        except ValueError:
            buckets = {}

    for ev in events:
        d_str, h_int = _ms_to_local_day_hour(ev["tsMs"])
        if granularity == "hour":
            k = f"{d_str} {h_int:02d}:00"
            lbl = f"{h_int:02d}:00"
        else:
            k = d_str
            lbl = d_str[5:]
        b = buckets.get(k)
        if b is None:
            b = _empty_bucket(k, lbl)
            buckets[k] = b
        b["requests"] += 1
        b["inputTokens"] += ev["inputTokens"]
        b["outputTokens"] += ev["outputTokens"]
        b["cacheReadTokens"] += ev["cacheReadTokens"]
        b["cacheWriteTokens"] += ev["cacheWriteTokens"]
        b["totalTokens"] += ev["totalTokens"]
        b["costUsd"] += ev["costUsd"]
        ag = ev["agent"]
        if ag in b["byAgent"]:
            b["byAgent"][ag]["tokens"] += ev["totalTokens"]
            b["byAgent"][ag]["costUsd"] += ev["costUsd"]
            b["byAgent"][ag]["requests"] += 1

    ordered = [buckets[k] for k in sorted(buckets.keys())]
    for b in ordered:
        b["costUsd"] = round(b["costUsd"], 6)
        for ag in AGENT_ORDER:
            b["byAgent"][ag]["costUsd"] = round(b["byAgent"][ag]["costUsd"], 6)
    return ordered


def _build_heatmap_53w(
    events: Sequence[Dict[str, Any]],
    today_date: date,
) -> List[Dict[str, Any]]:
    days_since_sun = (today_date.weekday() + 1) % 7
    end_day = today_date
    start_day = end_day - timedelta(days=52 * 7 + days_since_sun)
    by_day: Dict[str, Dict[str, Any]] = {}
    cur = start_day
    while cur <= end_day:
        ds = cur.isoformat()
        by_day[ds] = {
            "date": ds,
            "requests": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "totalTokens": 0,
            "costUsd": 0.0,
            "cacheHitRate": 0.0,
        }
        cur += timedelta(days=1)

    for ev in events:
        ds, _ = _ms_to_local_day_hour(ev["tsMs"])
        cell = by_day.get(ds)
        if cell is None:
            continue
        cell["requests"] += 1
        cell["inputTokens"] += ev["inputTokens"]
        cell["outputTokens"] += ev["outputTokens"]
        cell["cacheReadTokens"] += ev["cacheReadTokens"]
        cell["cacheWriteTokens"] += ev["cacheWriteTokens"]
        cell["totalTokens"] += ev["totalTokens"]
        cell["costUsd"] += ev["costUsd"]

    out: List[Dict[str, Any]] = []
    for ds in sorted(by_day.keys()):
        c = by_day[ds]
        c["costUsd"] = round(c["costUsd"], 6)
        c["cacheHitRate"] = compute_cache_hit_rate(c["inputTokens"], c["cacheWriteTokens"], c["cacheReadTokens"])
        out.append(c)
    return out


def _aggregate_breakdowns(
    events: Sequence[Dict[str, Any]],
    total_cost: float,
    total_tokens: int,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    models_map: Dict[str, Dict[str, Any]] = {}
    agents_map: Dict[str, Dict[str, Any]] = {}
    ws_map: Dict[str, Dict[str, Any]] = {}

    for ev in events:
        has_tps = ev["durationMs"] >= MIN_VALID_TURN_MS and ev["outputTokens"] >= MIN_TPS_OUTPUT_TOKENS
        mk = ev["model"]
        mm = models_map.get(mk)
        if mm is None:
            mm = {
                "model": mk,
                "agents": set(),
                "requests": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "timedOut": 0,
                "timedMs": 0,
                "costUsd": 0.0,
                "pricingMatch": ev["pricingMatch"],
            }
            models_map[mk] = mm
        elif mm["pricingMatch"] != ev["pricingMatch"]:
            mm["pricingMatch"] = _combined_pricing_match(mm["pricingMatch"], ev["pricingMatch"])
        mm["agents"].add(ev["agent"])
        mm["requests"] += 1
        mm["inputTokens"] += ev["inputTokens"]
        mm["outputTokens"] += ev["outputTokens"]
        mm["cacheReadTokens"] += ev["cacheReadTokens"]
        mm["cacheWriteTokens"] += ev["cacheWriteTokens"]
        mm["reasoningTokens"] += ev["reasoningTokens"]
        mm["totalTokens"] += ev["totalTokens"]
        mm["costUsd"] += ev["costUsd"]
        if has_tps:
            mm["timedOut"] += ev["outputTokens"]
            mm["timedMs"] += ev["durationMs"]

        ak = ev["agent"]
        am = agents_map.get(ak)
        if am is None:
            am = {
                "agent": ak,
                "label": AGENT_LABELS.get(ak, ak),
                "requests": 0,
                "sessions": set(),
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "timedOut": 0,
                "timedMs": 0,
                "costUsd": 0.0,
                "modelTokens": defaultdict(int),
            }
            agents_map[ak] = am
        am["requests"] += 1
        am["sessions"].add(ev["sessionId"])
        am["inputTokens"] += ev["inputTokens"]
        am["outputTokens"] += ev["outputTokens"]
        am["cacheReadTokens"] += ev["cacheReadTokens"]
        am["cacheWriteTokens"] += ev["cacheWriteTokens"]
        am["reasoningTokens"] += ev["reasoningTokens"]
        am["totalTokens"] += ev["totalTokens"]
        am["costUsd"] += ev["costUsd"]
        am["modelTokens"][mk] += ev["totalTokens"]
        if has_tps:
            am["timedOut"] += ev["outputTokens"]
            am["timedMs"] += ev["durationMs"]

        wk = ev["workspaceId"]
        wm = ws_map.get(wk)
        if wm is None:
            wm = {
                "workspaceId": wk,
                "workspaceLabel": ev["workspaceLabel"],
                "requests": 0,
                "sessions": set(),
                "totalTokens": 0,
                "costUsd": 0.0,
                "agentTokens": defaultdict(int),
                "modelTokens": defaultdict(int),
            }
            ws_map[wk] = wm
        wm["requests"] += 1
        wm["sessions"].add(ev["sessionId"])
        wm["totalTokens"] += ev["totalTokens"]
        wm["costUsd"] += ev["costUsd"]
        wm["agentTokens"][ak] += ev["totalTokens"]
        wm["modelTokens"][mk] += ev["totalTokens"]

    by_model = []
    for mm in models_map.values():
        agents_sorted = sorted(mm["agents"])
        by_model.append(
            {
                "model": mm["model"],
                "agent": agents_sorted[0] if agents_sorted else "unknown",
                "agents": agents_sorted,
                "requests": mm["requests"],
                "inputTokens": mm["inputTokens"],
                "outputTokens": mm["outputTokens"],
                "cacheReadTokens": mm["cacheReadTokens"],
                "cacheWriteTokens": mm["cacheWriteTokens"],
                "reasoningTokens": mm["reasoningTokens"],
                "totalTokens": mm["totalTokens"],
                "cacheHitRate": compute_cache_hit_rate(mm["inputTokens"], mm["cacheWriteTokens"], mm["cacheReadTokens"]),
                "avgEffectiveTps": compute_effective_tps(mm["timedOut"], mm["timedMs"]),
                "costUsd": round(mm["costUsd"], 6),
                "shareCost": round((mm["costUsd"] / total_cost) * 100.0, 1) if total_cost > 0 else 0.0,
                "shareTokens": round((mm["totalTokens"] / total_tokens) * 100.0, 1) if total_tokens > 0 else 0.0,
                "pricingMatch": mm["pricingMatch"],
            }
        )
    by_model.sort(key=lambda x: (-x["costUsd"], -x["totalTokens"], x["model"]))

    by_agent = []
    for ak in AGENT_ORDER:
        am = agents_map.get(ak)
        if am is None:
            by_agent.append(
                {
                    "agent": ak,
                    "label": AGENT_LABELS.get(ak, ak),
                    "requests": 0,
                    "sessions": 0,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "reasoningTokens": 0,
                    "totalTokens": 0,
                    "cacheHitRate": 0.0,
                    "avgEffectiveTps": None,
                    "costUsd": 0.0,
                    "shareCost": 0.0,
                    "shareTokens": 0.0,
                    "topModel": "",
                }
            )
            continue
        top_model = max(am["modelTokens"].items(), key=lambda kv: kv[1])[0] if am["modelTokens"] else ""
        by_agent.append(
            {
                "agent": ak,
                "label": am["label"],
                "requests": am["requests"],
                "sessions": len(am["sessions"]),
                "inputTokens": am["inputTokens"],
                "outputTokens": am["outputTokens"],
                "cacheReadTokens": am["cacheReadTokens"],
                "cacheWriteTokens": am["cacheWriteTokens"],
                "reasoningTokens": am["reasoningTokens"],
                "totalTokens": am["totalTokens"],
                "cacheHitRate": compute_cache_hit_rate(am["inputTokens"], am["cacheWriteTokens"], am["cacheReadTokens"]),
                "avgEffectiveTps": compute_effective_tps(am["timedOut"], am["timedMs"]),
                "costUsd": round(am["costUsd"], 6),
                "shareCost": round((am["costUsd"] / total_cost) * 100.0, 1) if total_cost > 0 else 0.0,
                "shareTokens": round((am["totalTokens"] / total_tokens) * 100.0, 1) if total_tokens > 0 else 0.0,
                "topModel": top_model,
            }
        )
    by_agent.sort(key=lambda x: (-x["costUsd"], -x["totalTokens"], AGENT_ORDER.index(x["agent"])))

    by_workspace = []
    for wm in ws_map.values():
        top_ag = max(wm["agentTokens"].items(), key=lambda kv: kv[1])[0] if wm["agentTokens"] else ""
        top_md = max(wm["modelTokens"].items(), key=lambda kv: kv[1])[0] if wm["modelTokens"] else ""
        by_workspace.append(
            {
                "workspaceId": wm["workspaceId"],
                "workspaceLabel": wm["workspaceLabel"],
                "requests": wm["requests"],
                "sessions": len(wm["sessions"]),
                "totalTokens": wm["totalTokens"],
                "costUsd": round(wm["costUsd"], 6),
                "shareCost": round((wm["costUsd"] / total_cost) * 100.0, 1) if total_cost > 0 else 0.0,
                "topAgent": top_ag,
                "topModel": top_md,
            }
        )
    by_workspace.sort(key=lambda x: (-x["costUsd"], -x["totalTokens"], x["workspaceLabel"]))

    return by_model, by_agent, by_workspace


def _cached_usage(
    key: Tuple[Any, ...], now_ms: int, ag_sigs: Tuple[Optional[Tuple[Any, ...]], ...],
    home: pathlib.Path, agent_lens_home: Optional[pathlib.Path], sync_conn: Optional[sqlite3.Connection],
    *, other_pages: bool = False,
) -> Optional[Dict[str, Any]]:
    """Reuse historical totals without freezing time-sensitive local activity."""
    with _USAGE_QUERY_CACHE_LOCK:
        entry = _USAGE_QUERY_CACHE.get(key)
        if entry is None and other_pages:
            # Dashboard keys differ only in their final (limit, offset) pair.
            # Recheck the same live/clock rules for a neighboring page.
            prefix = key[:-2]
            for candidate in reversed(_USAGE_QUERY_CACHE):
                if candidate[:-2] == prefix:
                    key = candidate
                    entry = _USAGE_QUERY_CACHE[key]
                    break
    if entry is None:
        return None
    captured_ms, cached_sigs, cached = entry
    # A rolling block's remaining minutes, progress and burn rates change even without writes.
    if cached["activeBlock"] and captured_ms // 60_000 != now_ms // 60_000:
        return None
    result = dict(cached)
    tick = captured_ms // 1000 != now_ms // 1000
    refresh_live = cached_sigs != ag_sigs or (tick and bool(cached["liveSessions"]))
    refresh_quota = tick and bool(cached["quotas"])
    if refresh_live or refresh_quota:
        conn = sync_conn if sync_conn is not None else _open_cache_db(agent_lens_home)
        try:
            if refresh_live:
                result["liveSessions"], result["liveSummary"] = _build_live_sessions(
                    conn, home, now_ms, load_pricing_config(home)["customModels"], ag_sigs=ag_sigs
                )
            if refresh_quota:
                result["quotas"] = _load_codex_quotas(conn, now_ms)
        finally:
            if sync_conn is None:
                conn.close()
        with _USAGE_QUERY_CACHE_LOCK:
            if _USAGE_QUERY_CACHE.get(key) is entry:
                _USAGE_QUERY_CACHE[key] = (now_ms, ag_sigs, result)
    return dict(result)


def _remember_usage(key, now_ms, ag_sigs, payload):
    with _USAGE_QUERY_CACHE_LOCK:
        if key not in _USAGE_QUERY_CACHE and len(_USAGE_QUERY_CACHE) >= _MAX_USAGE_QUERY_CACHE:
            _USAGE_QUERY_CACHE.pop(next(iter(_USAGE_QUERY_CACHE)), None)
        _USAGE_QUERY_CACHE[key] = (now_ms, ag_sigs, payload)


def get_usage_dashboard(
    home_dir: Optional[pathlib.Path] = None,
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    range_key: str = "7d",
    start_date: str = "",
    end_date: str = "",
    agent: str = "",
    model: str = "",
    workspace: str = "",
    limit: int = 50,
    offset: int = 0,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    home = (home_dir or pathlib.Path.home()).expanduser()
    sync_conn: Optional[sqlite3.Connection] = None
    if sync_usage_index is _DEFAULT_SYNC_USAGE_INDEX:
        cache_stats, sync_conn = _sync_usage_index_inner(
            home, agent_lens_home=agent_lens_home, force=force_refresh, keep_conn=True
        )
    else:
        cache_stats = sync_usage_index(home, agent_lens_home=agent_lens_home, force=force_refresh)

    try:
        now_local = datetime.now().astimezone()
        now_ms = int(now_local.timestamp() * 1000)
        rk, start_ms, end_ms, resolved_start, resolved_end, granularity = _resolve_date_window(
            range_key, start_date, end_date, now_local
        )
        agent_f = agent.strip().lower() if agent.strip().lower() in AGENT_LABELS else ""
        model_f = model.strip()
        ws_f = workspace.strip()
        lim = max(1, min(200, int(limit or 50)))
        off = max(0, int(offset or 0))

        db_path = resolve_agent_lens_home(agent_lens_home) / "usage_cache_v1.sqlite"
        db_sig = _usage_index_sig(db_path)
        pricing_sig = _optional_file_stat_sig(_pricing_config_path(home))
        ag_sigs = _ag_summaries_stat_sigs(home)
        q_cache_key: Optional[Tuple[Any, ...]] = None
        if db_sig is not None and rk != "24h":
            q_cache_key = (
                "dashboard",
                os.path.realpath(str(home)),
                db_sig,
                pricing_sig,
                rk,
                resolved_start,
                resolved_end,
                granularity,
                (start_ms, end_ms, now_local.date(), now_local.utcoffset()),
                agent_f,
                model_f,
                ws_f,
                lim,
                off,
            )
            if not force_refresh:
                res_copy = _cached_usage(q_cache_key, now_ms, ag_sigs, home, agent_lens_home, sync_conn,
                                         other_pages=True)
                if res_copy is not None and (res_copy["logs"]["limit"], res_copy["logs"]["offset"]) != (lim, off):
                    conn = sync_conn if sync_conn is not None else _open_cache_db(agent_lens_home)
                    sync_conn = None
                    try:
                        items = _query_logs_page(
                            conn, start_ms=start_ms, end_ms=end_ms, agent=agent_f, model=model_f,
                            workspace=ws_f, limit=lim, offset=off,
                            custom_models=load_pricing_config(home)["customModels"], pricing_memo={},
                        )
                    finally:
                        conn.close()
                    # The page and its totals must belong to the same index and price list.
                    if (db_sig != _usage_index_sig(db_path)
                            or pricing_sig != _optional_file_stat_sig(_pricing_config_path(home))):
                        res_copy = None
                        q_cache_key = None
                    else:
                        res_copy["logs"] = {**res_copy["logs"], "items": items, "limit": lim, "offset": off}
                        _remember_usage(q_cache_key, now_ms, ag_sigs, dict(res_copy))
                if res_copy is not None:
                    res_copy["scannedAt"] = now_scanned_at()
                    res_copy["cacheStats"] = {
                        **res_copy["cacheStats"],
                        **cache_stats,
                        "filesTotal": res_copy["cacheStats"]["filesTotal"],
                    }
                    return res_copy

        pricing_cfg = load_pricing_config(home)
        custom_models = pricing_cfg["customModels"]
        pricing_memo: Dict[str, Tuple[float, float, float, float, str]] = {}

        conn = sync_conn if sync_conn is not None else _open_cache_db(agent_lens_home)
        sync_conn = None
        try:
            # Keep the aggregates and rows on a single SQLite snapshot while
            # another request may be appending new usage.
            conn.execute("BEGIN")
            all_models, all_workspaces, total_events_db, total_files_db = _load_rollup_filter_meta(conn)
            cache_stats["filesTotal"] = total_files_db

            hm_start_dt = datetime(
                (now_local.date() - timedelta(days=372)).year,
                (now_local.date() - timedelta(days=372)).month,
                (now_local.date() - timedelta(days=372)).day,
                tzinfo=now_local.tzinfo,
            )
            hm_start_ms = int(hm_start_dt.timestamp() * 1000)
            today_start = datetime(now_local.year, now_local.month, now_local.day, tzinfo=now_local.tzinfo)
            today_start_ms = int(today_start.timestamp() * 1000)
            seven_day_ms = now_ms - 7 * DAY_MS

            win_rollups, win_sessions = _query_rollup_window(
                conn,
                start_ms=start_ms,
                end_ms=end_ms,
                agent=agent_f,
                model=model_f,
                workspace=ws_f,
                need_sessions=True,
            )

            # Exact today window: [today_start_ms, query_end)
            query_end = None if (end_ms is None or end_ms < now_ms) else end_ms
            can_reuse_today = (
                today_start_ms % HOUR_MS == 0
                and (start_ms is None or (start_ms <= today_start_ms and start_ms % HOUR_MS == 0))
                and end_ms == query_end
                and (query_end is None or query_end % HOUR_MS == 0)
            )
            if can_reuse_today:
                today_h = today_start_ms // HOUR_MS
                today_rollups = [r for r in win_rollups if int(r[0]) >= today_h]
            else:
                today_rollups, _ = _query_rollup_window(
                    conn,
                    start_ms=today_start_ms,
                    end_ms=query_end,
                    agent=agent_f,
                    model=model_f,
                    workspace=ws_f,
                    need_sessions=False,
                )
            today_cost, today_tokens, today_requests = _summarize_rollup_totals_only(
                today_rollups, custom_models, pricing_memo
            )

            # 5-hour blocks window
            need_extra_blocks = rk not in ("7d", "14d", "30d", "all", "custom")
            if need_extra_blocks:
                block_rollups, _ = _query_rollup_window(
                    conn,
                    start_ms=seven_day_ms,
                    end_ms=query_end,
                    agent=agent_f,
                    model=model_f,
                    workspace=ws_f,
                    need_sessions=False,
                )
            else:
                block_rollups = win_rollups
            active_block, blocks = _build_5h_blocks_from_rollups(
                block_rollups, now_ms, custom_models, pricing_memo
            )

            # 53-week heatmap
            if start_ms is None and end_ms is None and hm_start_ms % HOUR_MS == 0:
                hm_h = hm_start_ms // HOUR_MS
                hm_rollups = [r for r in win_rollups if int(r[0]) >= hm_h]
                heatmap = _build_heatmap_53w_from_rollups(
                    hm_rollups, now_local.date(), custom_models, pricing_memo
                )
            else:
                heatmap = _query_heatmap_53w_compact(
                    conn,
                    hm_start_ms=hm_start_ms,
                    agent=agent_f,
                    model=model_f,
                    workspace=ws_f,
                    custom_models=custom_models,
                    pricing_memo=pricing_memo,
                    today_date=now_local.date(),
                )

            page_items = _query_logs_page(
                conn,
                start_ms=start_ms,
                end_ms=end_ms,
                agent=agent_f,
                model=model_f,
                workspace=ws_f,
                limit=lim,
                offset=off,
                custom_models=custom_models,
                pricing_memo=pricing_memo,
            )

            quotas = _load_codex_quotas(conn, now_ms)
            conn.execute("COMMIT")  # Live title discovery may update its own metadata.
            live_sessions, live_summary = _build_live_sessions(
                conn, home, now_ms, custom_models, ag_sigs=ag_sigs
            )
        finally:
            conn.close()

        trend_start = resolved_start
        if rk == "all" and win_rollups:
            earliest_h = min(int(r[0]) for r in win_rollups)
            earliest_day, _ = _ms_to_local_day_hour(earliest_h * HOUR_MS)
            trend_start = max(resolved_start, earliest_day)

        summary, trends, by_model, by_agent, by_workspace = _aggregate_from_rollups(
            win_rollups,
            win_sessions,
            custom_models,
            pricing_memo,
            need_trends=True,
            granularity=granularity,
            trend_start=trend_start,
            trend_end=resolved_end,
            now_dt=now_local,
            range_key=rk,
            need_workspaces=True,
        )
        summary["todayCostUsd"] = today_cost
        summary["todayTokens"] = today_tokens
        summary["todayRequests"] = today_requests

        payload = {
            "ok": True,
            "scannedAt": now_scanned_at(),
            "cacheStats": {**cache_stats, "totalEvents": total_events_db},
            "range": rk,
            "startDate": trend_start,
            "endDate": resolved_end,
            "granularity": granularity,
            "currency": pricing_cfg["currency"],
            "exchangeRates": pricing_cfg["exchangeRates"],
            "pricingCatalog": _build_pricing_catalog(all_models, custom_models, pricing_memo),
            "summary": summary,
            "liveSummary": live_summary,
            "liveSessions": live_sessions,
            "quotas": quotas,
            "activeBlock": active_block,
            "blocks": blocks,
            "heatmap": heatmap,
            "trends": trends,
            "byModel": by_model,
            "byAgent": by_agent,
            "byWorkspace": by_workspace,
            "logs": {
                "total": summary["totalRequests"],
                "limit": lim,
                "offset": off,
                "items": page_items,
            },
            "filterOptions": {
                "agents": [{"id": a, "label": AGENT_LABELS[a]} for a in AGENT_ORDER],
                "models": all_models,
                "workspaces": all_workspaces,
            },
        }
        if (q_cache_key is not None and db_sig == _usage_index_sig(db_path)
                and pricing_sig == _optional_file_stat_sig(_pricing_config_path(home))):
            _remember_usage(q_cache_key, now_ms, ag_sigs, payload)
        return dict(payload)
    finally:
        if sync_conn is not None:
            sync_conn.close()


def get_usage_day_drilldown(
    home_dir: Optional[pathlib.Path] = None,
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    start_date: str,
    end_date: str = "",
    agent: str = "",
    model: str = "",
    workspace: str = "",
) -> Dict[str, Any]:
    home = (home_dir or pathlib.Path.home()).expanduser()
    if not _DATE_STR_RE.match(start_date or ""):
        return {"ok": False, "error": "invalid_date"}
    end_clean = end_date if _DATE_STR_RE.match(end_date or "") else start_date
    d0 = date.fromisoformat(start_date)
    d1 = date.fromisoformat(end_clean)
    if d0 > d1:
        d0, d1 = d1, d0

    sync_conn: Optional[sqlite3.Connection] = None
    if sync_usage_index is _DEFAULT_SYNC_USAGE_INDEX:
        _, sync_conn = _sync_usage_index_inner(home, agent_lens_home=agent_lens_home, force=False, keep_conn=True)
    else:
        sync_usage_index(home, agent_lens_home=agent_lens_home, force=False)

    pricing_cfg = load_pricing_config(home)
    now_local = datetime.now().astimezone()
    start_ms = int(datetime(d0.year, d0.month, d0.day, tzinfo=now_local.tzinfo).timestamp() * 1000)
    end_ms = int((datetime(d1.year, d1.month, d1.day, tzinfo=now_local.tzinfo) + timedelta(days=1)).timestamp() * 1000)

    agent_f = agent.strip().lower() if agent.strip().lower() in AGENT_LABELS else ""
    conn = sync_conn if sync_conn is not None else _open_cache_db(agent_lens_home)
    try:
        win_rollups, win_sessions = _query_rollup_window(
            conn,
            start_ms=start_ms,
            end_ms=end_ms,
            agent=agent_f,
            model=model.strip(),
            workspace=workspace.strip(),
            need_sessions=True,
        )
    finally:
        conn.close()

    granularity = "hour" if d0 == d1 else "day"
    summary, trends, by_model, by_agent, _ = _aggregate_from_rollups(
        win_rollups,
        win_sessions,
        pricing_cfg["customModels"],
        {},
        need_trends=True,
        granularity=granularity,
        trend_start=d0.isoformat(),
        trend_end=d1.isoformat(),
        now_dt=now_local,
        range_key="custom",
        need_workspaces=False,
    )
    return {
        "ok": True,
        "startDate": d0.isoformat(),
        "endDate": d1.isoformat(),
        "granularity": granularity,
        "summary": summary,
        "trends": trends,
        "topModels": by_model[:6],
        "byAgent": [a for a in by_agent if a["requests"] > 0],
    }


def get_usage_summary(
    home_dir: Optional[pathlib.Path] = None,
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Compact high-speed summary payload powering the native macOS Menu Bar app."""
    home = (home_dir or pathlib.Path.home()).expanduser()
    sync_conn: Optional[sqlite3.Connection] = None
    if sync_usage_index is _DEFAULT_SYNC_USAGE_INDEX:
        cache_stats, sync_conn = _sync_usage_index_inner(
            home, agent_lens_home=agent_lens_home, force=force_refresh, keep_conn=True
        )
    else:
        cache_stats = sync_usage_index(home, agent_lens_home=agent_lens_home, force=force_refresh)

    try:
        now_local = datetime.now().astimezone()
        now_ms = int(now_local.timestamp() * 1000)
        today = now_local.date()

        db_path = resolve_agent_lens_home(agent_lens_home) / "usage_cache_v1.sqlite"
        db_sig = _usage_index_sig(db_path)
        pricing_sig = _optional_file_stat_sig(_pricing_config_path(home))
        ag_sigs = _ag_summaries_stat_sigs(home)
        sum_key = ("summary", os.path.realpath(str(home)), db_sig, pricing_sig, today, now_local.utcoffset())
        if db_sig is not None and not force_refresh:
            res_copy = _cached_usage(sum_key, now_ms, ag_sigs, home, agent_lens_home, sync_conn)
            if res_copy is not None:
                res_copy["scannedAt"] = now_scanned_at()
                res_copy["cacheStats"] = cache_stats
                return res_copy

        pricing_cfg = load_pricing_config(home)
        custom_models = pricing_cfg["customModels"]
        pricing_memo: Dict[str, Tuple[float, float, float, float, str]] = {}

        start_30d = datetime(
            (today - timedelta(days=29)).year,
            (today - timedelta(days=29)).month,
            (today - timedelta(days=29)).day,
            tzinfo=now_local.tzinfo,
        )
        start_7d = datetime(
            (today - timedelta(days=6)).year,
            (today - timedelta(days=6)).month,
            (today - timedelta(days=6)).day,
            tzinfo=now_local.tzinfo,
        )
        start_today = datetime(today.year, today.month, today.day, tzinfo=now_local.tzinfo)

        ms_30d = int(start_30d.timestamp() * 1000)
        ms_7d = int(start_7d.timestamp() * 1000)
        ms_today = int(start_today.timestamp() * 1000)

        hour_aligned_3tier = (ms_30d % HOUR_MS == 0) and (ms_7d % HOUR_MS == 0) and (ms_today % HOUR_MS == 0)
        conn = sync_conn if sync_conn is not None else _open_cache_db(agent_lens_home)
        sync_conn = None
        try:
            conn.execute("BEGIN")
            if hour_aligned_3tier:
                (
                    sum_today, sum_7d, sum_30d,
                    models_today, models_7d, models_30d,
                    agents_today, agents_7d, agents_30d,
                    daily7_out, active_block, blocks_count,
                ) = _query_and_aggregate_summary_3tier_fast(
                    conn,
                    ms_30d // HOUR_MS,
                    ms_7d // HOUR_MS,
                    ms_today // HOUR_MS,
                    today,
                    now_ms,
                    custom_models,
                    pricing_memo,
                )
            else:
                r_30d, s_30d = _query_rollup_window(conn, start_ms=ms_30d, need_sessions=True)
                r_7d, s_7d = _query_rollup_window(conn, start_ms=ms_7d, need_sessions=True)
                r_today, s_today = _query_rollup_window(conn, start_ms=ms_today, need_sessions=True)
            quotas = _load_codex_quotas(conn, now_ms)
            conn.execute("COMMIT")  # Live title discovery may update its own metadata.
            live_sessions, live_summary = _build_live_sessions(
                conn, home, now_ms, custom_models, ag_sigs=ag_sigs
            )
        finally:
            conn.close()

        if not hour_aligned_3tier:
            sum_today, _, models_today, agents_today, _ = _aggregate_from_rollups(
                r_today, s_today, custom_models, pricing_memo, need_trends=False, need_workspaces=False
            )
            sum_7d, daily_7, models_7d, agents_7d, _ = _aggregate_from_rollups(
                r_7d,
                s_7d,
                custom_models,
                pricing_memo,
                need_trends=True,
                granularity="day",
                trend_start=(today - timedelta(days=6)).isoformat(),
                trend_end=today.isoformat(),
                now_dt=now_local,
                range_key="7d",
                need_workspaces=False,
            )
            daily7_out = [
                {"date": d["bucket"], "label": d["label"], "tokens": d["totalTokens"], "costUsd": d["costUsd"], "requests": d["requests"]}
                for d in daily_7
            ]
            sum_30d, _, models_30d, agents_30d, _ = _aggregate_from_rollups(
                r_30d, s_30d, custom_models, pricing_memo, need_trends=False, need_workspaces=False
            )
            active_block, blocks_list = _build_5h_blocks_from_rollups(r_7d, now_ms, custom_models, pricing_memo)
            blocks_count = len(blocks_list)

        payload = {
            "ok": True,
            "scannedAt": now_scanned_at(),
            "cacheStats": cache_stats,
            "currency": pricing_cfg["currency"],
            "exchangeRates": pricing_cfg["exchangeRates"],
            "today": sum_today,
            "last7d": sum_7d,
            "last30d": sum_30d,
            "liveSummary": live_summary,
            "liveSessions": live_sessions,
            "quotas": quotas,
            "activeBlock": active_block,
            "recentBlocksCount": blocks_count,
            "daily7": daily7_out,
            "byAgentToday": agents_today,
            "byAgent7d": agents_7d,
            "byAgent30d": agents_30d,
            "topModelsToday": models_today[:5],
            "topModels7d": models_7d[:5],
            "topModels30d": models_30d[:5],
        }
        if (db_sig is not None and db_sig == _usage_index_sig(db_path)
                and pricing_sig == _optional_file_stat_sig(_pricing_config_path(home))):
            _remember_usage(sum_key, now_ms, ag_sigs, payload)
        return dict(payload)
    finally:
        if sync_conn is not None:
            sync_conn.close()


def _main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Backread local multi-agent usage statistics")
    parser.add_argument("--summary-json", action="store_true", help="Print compact JSON summary for macOS Menu Bar")
    parser.add_argument("--json", action="store_true", help="Print full dashboard JSON")
    parser.add_argument("--range", default="7d", choices=["today", "24h", "7d", "14d", "30d", "all"], help="Time range")
    parser.add_argument("--agent", default="", help="Filter by agent (antigravity|claude|codex|pi)")
    parser.add_argument("--refresh", action="store_true", help="Force immediate rescan check")
    parser.add_argument("--home", default="", help="Override HOME directory")
    args = parser.parse_args(list(argv) if argv is not None else None)

    home = pathlib.Path(args.home).expanduser() if args.home else None
    if args.summary_json:
        payload = get_usage_summary(home, force_refresh=args.refresh)
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 0
    payload = get_usage_dashboard(home, range_key=args.range, agent=args.agent, force_refresh=args.refresh)
    if args.json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 0
    s = payload["summary"]
    ls = payload["liveSummary"]
    tps_txt = f"{s['avgEffectiveTps']} tok/s" if s.get("avgEffectiveTps") else "—"
    sys.stdout.write(
        f"Backread Usage ({payload['range']}: {payload['startDate']}..{payload['endDate']})\n"
        f"  Live      : {ls['runningCount']} running / {ls['recentCount']} recent  |  Eff. Speed: {tps_txt}\n"
        f"  Est. Cost : ${s['totalCostUsd']:.4f} USD  |  Requests: {s['totalRequests']:,}\n"
        f"  Tokens    : {s['totalTokens']:,} (in {s['inputTokens']:,} / out {s['outputTokens']:,} / cacheR {s['cacheReadTokens']:,} / cacheW {s['cacheWriteTokens']:,})\n"
        f"  Cache Hit : {s['cacheHitRate']:.1f}%  |  Sessions: {s['activeSessions']}  |  Scan: {payload['cacheStats']['scanMs']}ms\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
