"""Read-only multi-agent token usage, live session & effective tok/s engine for Backread.

Scans local transcripts across Antigravity (~/.gemini/antigravity/brain),
Claude Code (~/.claude/projects), Codex (~/.codex/sessions), and Pi (~/.pi)
strictly read-only, maintaining an incremental SQLite index in AGENT_LENS_HOME.
Zero network requests, zero credential access, zero OAuth/MITM interception.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .parse_cache import cache_get, cache_put, is_path_under_home
from .runtime_paths import resolve_agent_lens_home
from .schema import display_path, now_scanned_at, parse_iso_timestamp, scrub_sensitive_text, ts_to_iso

_LOG = logging.getLogger(__name__)
_USAGE_LOCK = threading.Lock()
_USAGE_QUERY_CACHE_LOCK = threading.Lock()
_USAGE_QUERY_CACHE: Dict[Tuple[Any, ...], Tuple[Tuple[Optional[Tuple[Any, ...]], ...], Dict[str, Any]]] = {}
_MAX_USAGE_QUERY_CACHE = 64

USAGE_SCHEMA_REV = 2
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


def _ms_to_local_day_hour(ts_ms: int) -> Tuple[str, int]:
    hour_key = ts_ms // 3_600_000
    hit = _HOUR_BUCKET_CACHE.get(hour_key)
    if hit is not None:
        return hit
    dt = datetime.fromtimestamp(hour_key * 3600.0, tz=timezone.utc).astimezone()
    val = (dt.strftime("%Y-%m-%d"), dt.hour)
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
                            _LOG.debug("Ignoring malformed custom pricing for %s: %s", key, exc)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _LOG.debug("Could not read usage pricing config %s: %s", path, exc)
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
            _LOG.debug("Could not delete pricing config %s: %s", path, exc)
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
                    _LOG.debug("Ignoring invalid FX rate for %s: %s", ku, exc)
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
                _LOG.debug("Ignoring invalid model pricing for %s: %s", key, exc)

    out = {
        "currency": currency,
        "exchangeRates": rates,
        "customModels": custom_models,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError(f"Refusing to overwrite symlinked pricing config: {path}")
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
            _LOG.debug("Cleanup failed for temp pricing file %s: %s", tmp_name, exc)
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


def _open_cache_db(agent_lens_home: Optional[pathlib.Path] = None) -> sqlite3.Connection:
    root = resolve_agent_lens_home(agent_lens_home)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "usage_cache_v1.sqlite"
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")

    meta_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
    ).fetchone()
    need_reset = True
    if meta_exists:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_rev'").fetchone()
        if row is not None and str(row[0]) == str(USAGE_SCHEMA_REV):
            need_reset = False

    if need_reset:
        conn.executescript(
            """
            DROP TABLE IF EXISTS scanned_files;
            DROP TABLE IF EXISTS usage_events;
            DROP TABLE IF EXISTS meta;
            """
        )

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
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
        );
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
        );
        CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events(ts_ms);
        CREATE INDEX IF NOT EXISTS idx_usage_events_file ON usage_events(file_path);
        CREATE INDEX IF NOT EXISTS idx_usage_events_agent_ts ON usage_events(agent, ts_ms);
        CREATE INDEX IF NOT EXISTS idx_usage_events_session ON usage_events(session_id, ts_ms);
        """
    )
    if need_reset:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_rev', ?)",
            (str(USAGE_SCHEMA_REV),),
        )
        conn.commit()
    return conn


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


def _optional_file_stat_sig(path: pathlib.Path) -> Optional[Tuple[str, int, int, int]]:
    try:
        real = os.path.realpath(str(path))
        st = os.stat(real)
        return (real, int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _ag_summaries_stat_sigs(home_dir: pathlib.Path) -> Tuple[Optional[Tuple[Any, ...]], ...]:
    return tuple(
        _sqlite_db_stat_sig(home_dir / ".gemini" / sub / "conversation_summaries.db")
        for sub in ("antigravity", "antigravity-cli", "antigravity-ide")
    )


def _discover_agent_log_files(home_dir: pathlib.Path) -> List[Tuple[str, pathlib.Path]]:
    found: List[Tuple[str, pathlib.Path]] = []
    claude_root = home_dir / ".claude" / "projects"
    for p in _scandir_jsonl(claude_root):
        found.append(("claude", p))
    codex_root = home_dir / ".codex" / "sessions"
    for p in _scandir_jsonl(codex_root):
        found.append(("codex", p))
    ag_root = home_dir / ".gemini" / "antigravity" / "brain"
    ag_root_str = str(ag_root)
    if os.path.isdir(ag_root_str):
        try:
            with os.scandir(ag_root_str) as it:
                for entry in it:
                    try:
                        if not entry.is_dir(follow_symlinks=True):
                            continue
                    except OSError:
                        continue
                    cand = os.path.join(entry.path, ".system_generated", "logs", "transcript.jsonl")
                    if os.path.isfile(cand):
                        found.append(("antigravity", pathlib.Path(cand)))
        except OSError as exc:
            _LOG.debug("Antigravity log discovery error: %s", exc)
    pi_root = home_dir / ".pi"
    for p in _scandir_jsonl(pi_root, skip_dirs=_PI_SKIP_DIRS):
        found.append(("pi", p))
    return found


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

    try:
        with file_path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                line_start = fh.tell()
                raw = fh.readline()
                if not raw:
                    break
                end_offset = fh.tell()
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
                    obj = json.loads(raw.decode("utf-8", errors="ignore"))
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
                eff_ts = ts_ms or int(file_path.stat().st_mtime * 1000)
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
        _LOG.debug("Claude file parse error %s: %s", file_path, exc)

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

    try:
        with file_path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                line_start = fh.tell()
                raw = fh.readline()
                if not raw:
                    break
                end_offset = fh.tell()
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
                    obj = json.loads(raw.decode("utf-8", errors="ignore"))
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

                    eff_ts = ts_ms or int(file_path.stat().st_mtime * 1000)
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
        _LOG.debug("Codex file parse error %s: %s", file_path, exc)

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

    try:
        with file_path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                line_start = fh.tell()
                raw = fh.readline()
                if not raw:
                    break
                end_offset = fh.tell()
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
                    obj = json.loads(raw.decode("utf-8", errors="ignore"))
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
                eff_ts = ts_ms or int(file_path.stat().st_mtime * 1000)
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
        _LOG.debug("Antigravity file parse error %s: %s", file_path, exc)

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
    session_id = state.get("session_id") or f"pi:{file_path.stem}"
    ws_id = state.get("workspace_id") or "unbound"
    ws_label = state.get("workspace_label") or "Unbound workspace"
    last_model = state.get("last_model") or ""
    session_title = state.get("session_title") or ""
    last_event_ts_ms = int(state.get("last_event_ts_ms") or 0)
    last_phase = str(state.get("last_phase") or "idle")
    is_running_hint = int(state.get("is_running_hint") or 0)
    end_offset = start_offset

    try:
        with file_path.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                line_start = fh.tell()
                raw = fh.readline()
                if not raw:
                    break
                end_offset = fh.tell()
                has_usage = b'"usage"' in raw
                is_meta = (
                    (ws_id == "unbound" and b'"session"' in raw)
                    or b'"toolResult"' in raw
                    or (not session_title and b'"user"' in raw)
                )
                if not has_usage and not is_meta:
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8", errors="ignore"))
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
                eff_ts = outer_ts or start_ms or int(file_path.stat().st_mtime * 1000)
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
        _LOG.debug("Pi file parse error %s: %s", file_path, exc)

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


def sync_usage_index(
    home_dir: Optional[pathlib.Path] = None,
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Incrementally index all local agent log files into usage_cache_v1.sqlite."""
    home = (home_dir or pathlib.Path.home()).expanduser()
    cache_key = f"{os.path.realpath(str(home))}|{os.path.realpath(str(resolve_agent_lens_home(agent_lens_home)))}"
    now_mono = time.monotonic()

    with _USAGE_LOCK:
        last_ts = _LAST_SYNC_TS.get(cache_key)
        if not force and last_ts is not None and (now_mono - last_ts) < _SYNC_MIN_INTERVAL_SEC:
            return {"scanMs": 0.0, "filesTotal": 0, "filesReparsed": 0, "skippedThrottle": True}

        t0 = time.perf_counter()
        conn = _open_cache_db(agent_lens_home)
        try:
            existing: Dict[str, Dict[str, Any]] = {}
            cur = conn.execute(
                """
                SELECT file_path, agent, mtime_ns, size_bytes, last_offset,
                       session_id, workspace_id, workspace_label, last_model,
                       session_title, last_event_ts_ms, last_phase, is_running_hint,
                       turn_anchor_ms, pending_dedup_key, pending_start_ms,
                       prev_tot_in, prev_tot_cr, prev_tot_cw, prev_tot_out,
                       prev_tot_reas, prev_tot_all, rate_limit_json
                FROM scanned_files
                """
            )
            for row in cur.fetchall():
                existing[str(row[0])] = {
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

            discovered = _discover_agent_log_files(home)
            seen_keys = set()
            reparsed = 0
            parsers = {
                "claude": _parse_claude_chunk,
                "codex": _parse_codex_chunk,
                "antigravity": _parse_antigravity_chunk,
                "pi": _parse_pi_chunk,
            }

            dir_real_cache: Dict[str, str] = {}
            for agent, path in discovered:
                p_str = str(path)
                try:
                    st = os.stat(p_str)
                except OSError:
                    continue
                if os.path.islink(p_str):
                    fkey = os.path.realpath(p_str)
                else:
                    parent_s, base_s = os.path.split(p_str)
                    parent_real = dir_real_cache.get(parent_s)
                    if parent_real is None:
                        parent_real = os.path.realpath(parent_s)
                        dir_real_cache[parent_s] = parent_real
                    fkey = os.path.join(parent_real, base_s)
                seen_keys.add(fkey)
                prev = existing.get(fkey)
                if prev is not None and prev["mtime_ns"] == st.st_mtime_ns and prev["size_bytes"] == st.st_size:
                    continue

                reparsed += 1
                if prev is not None and st.st_size >= prev["size_bytes"] and prev["last_offset"] > 0:
                    start_offset = prev["last_offset"]
                    state = dict(prev)
                else:
                    start_offset = 0
                    state = {}
                    if prev is not None:
                        conn.execute("DELETE FROM usage_events WHERE file_path = ?", (fkey,))

                rows, backfills, end_offset, next_state = parsers[agent](path, fkey, home, start_offset, state)
                if backfills:
                    conn.executemany(
                        "UPDATE usage_events SET duration_ms = ? WHERE file_path = ? AND dedup_key = ? AND duration_ms = 0",
                        backfills,
                    )
                if rows:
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
                        rows,
                    )
                conn.execute(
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
                    (
                        fkey,
                        agent,
                        int(st.st_mtime_ns),
                        int(st.st_size),
                        int(end_offset),
                        str(next_state.get("session_id") or ""),
                        str(next_state.get("workspace_id") or "unbound"),
                        str(next_state.get("workspace_label") or "Unbound workspace"),
                        str(next_state.get("last_model") or ""),
                        str(next_state.get("session_title") or ""),
                        int(next_state.get("last_event_ts_ms") or int(st.st_mtime_ns // 1_000_000)),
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
                    ),
                )

            stale_keys = [k for k in existing if k not in seen_keys]
            if stale_keys:
                conn.executemany("DELETE FROM scanned_files WHERE file_path = ?", [(k,) for k in stale_keys])
                conn.executemany("DELETE FROM usage_events WHERE file_path = ?", [(k,) for k in stale_keys])

            if reparsed > 0 or stale_keys:
                conn.commit()
            _LAST_SYNC_TS[cache_key] = time.monotonic()
            return {
                "scanMs": round((time.perf_counter() - t0) * 1000.0, 1),
                "filesTotal": len(seen_keys),
                "filesReparsed": reparsed,
                "skippedThrottle": False,
            }
        finally:
            conn.close()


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
) -> Dict[str, Dict[str, Any]]:
    """Read-only lookup of real titles, workspaces, and running/not_fully_idle state from Antigravity DBs."""
    meta: Dict[str, Dict[str, Any]] = {}
    wanted = {s for s in session_ids if s and ":" not in s}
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

            sql_active = (
                f"SELECT conversation_id, {sel_title}, {sel_ws}, {sel_st}, {sel_nfi}, {sel_kill}, {sel_mod}, {sel_par} "
                "FROM conversation_summaries "
                f"WHERE ({sel_st} LIKE '%RUNNING%' OR {sel_nfi} = 1) AND {sel_kill} = 0 "
                f"ORDER BY {sel_mod} DESC LIMIT 32"
            )
            rows = list(con.execute(sql_active).fetchall())
            if wanted:
                placeholders = ",".join("?" for _ in wanted)
                sql_wanted = (
                    f"SELECT conversation_id, {sel_title}, {sel_ws}, {sel_st}, {sel_nfi}, {sel_kill}, {sel_mod}, {sel_par} "
                    f"FROM conversation_summaries WHERE conversation_id IN ({placeholders})"
                )
                rows.extend(con.execute(sql_wanted, tuple(wanted)).fetchall())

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
                        _LOG.debug("Ignored malformed workspace_uris for %s: %s", cid, exc)
                entry = {
                    "title": scrub_sensitive_text(str(r[1] or "").strip())[:84],
                    "workspaceId": ws_id_db,
                    "workspaceLabel": ws_lbl_db,
                    "statusRaw": st_str,
                    "isTurnRunning": ("RUNNING" in st_str) and not killed,
                    "isNotFullyIdle": nfi and not killed,
                    "killed": killed,
                    "lastModifiedMs": mod_ms,
                    "parentId": str(r[7] or "").strip(),
                }
                prev = meta.get(cid)
                if prev is None or entry["lastModifiedMs"] >= prev["lastModifiedMs"]:
                    meta[cid] = entry
        except (sqlite3.Error, OSError) as exc:
            _LOG.debug("Antigravity summaries DB read skipped (%s): %s", db_path, exc)
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error as exc:
                    _LOG.debug("Ignored close error on summaries DB: %s", exc)
    return meta


def _load_codex_thread_titles(home_dir: pathlib.Path, session_ids: Sequence[str]) -> Dict[str, str]:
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
    out: Dict[str, str] = {}
    con: Optional[sqlite3.Connection] = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(threads)").fetchall()}
        if "id" not in cols:
            return {}
        title_parts = []
        if "name" in cols:
            title_parts.append("NULLIF(name, '')")
        if "title" in cols:
            title_parts.append("NULLIF(title, '')")
        if "first_user_message" in cols:
            title_parts.append("substr(COALESCE(first_user_message, ''), 1, 120)")
        if not title_parts:
            return {}
        expr = f"COALESCE({', '.join(title_parts)}, '')"
        placeholders = ",".join("?" for _ in tids)
        for tid, raw_t in con.execute(
            f"SELECT id, {expr} FROM threads WHERE id IN ({placeholders})",
            tuple(tids),
        ).fetchall():
            cleaned = _clean_title(raw_t)
            if cleaned:
                out[f"codex:{tid}"] = cleaned
    except (sqlite3.Error, OSError) as exc:
        _LOG.debug("Codex state DB title read skipped: %s", exc)
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error as exc:
                _LOG.debug("Ignored close error on codex DB: %s", exc)
    return out


def _build_live_sessions(
    conn: sqlite3.Connection,
    home_dir: pathlib.Path,
    now_ms: int,
    custom_models: Mapping[str, Mapping[str, float]],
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

    # Also pull any Antigravity session natively marked RUNNING or not_fully_idle=1 (e.g. long background task)
    recent_sids = [str(r[3] or "").strip() for r in rows]
    ag_meta = _load_antigravity_summaries_meta(home_dir, recent_sids)
    active_ag_ids = [
        cid
        for cid, info in ag_meta.items()
        if (info["isTurnRunning"] or info["isNotFullyIdle"]) and not info["killed"] and not info["parentId"]
    ]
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

    codex_titles = _load_codex_thread_titles(home_dir, list(seen_sids))

    sessions_by_id: Dict[str, Dict[str, Any]] = {}
    pricing_memo: Dict[str, Tuple[Dict[str, float], str]] = {}

    for row in rows:
        fpath, agent, mtime_ns, sid, ws_id, ws_label, model, title, last_ev_ms, phase, run_hint = row
        sid_s = str(sid or "").strip()
        if not sid_s or sid_s in sessions_by_id:
            continue
        ag_info = ag_meta.get(sid_s) if str(agent) == "antigravity" else None
        mtime_ms = int(mtime_ns // 1_000_000)
        eff_last_ms = max(mtime_ms, int(last_ev_ms or 0), int(ag_info["lastModifiedMs"]) if ag_info else 0)
        age_sec = max(0, int((now_ms - eff_last_ms) // 1000))

        ag_natively_running = bool(ag_info and (ag_info["isTurnRunning"] or ag_info["isNotFullyIdle"]))
        if not ag_natively_running and age_sec > LIVE_RECENT_WINDOW_SEC:
            continue

        if ag_info is not None:
            if ag_info["isTurnRunning"]:
                is_running = True
                eff_phase = str(phase) if str(phase) in ("tool_use", "reasoning") else "responding"
            elif ag_info["isNotFullyIdle"]:
                is_running = True
                eff_phase = "bg_task"
            else:
                is_running = age_sec <= 15 and not ag_info["killed"]
                eff_phase = str(phase or "idle")
        else:
            is_running = bool(
                age_sec <= 20
                or (age_sec <= LIVE_RUNNING_WINDOW_SEC and int(run_hint or 0) == 1)
            )
            eff_phase = str(phase or ("responding" if is_running else "idle"))

        # Aggregate totals + rolling recent effective tok/s for this session
        ev_rows = conn.execute(
            """
            SELECT model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                   duration_ms, provider_cost_usd
            FROM usage_events
            WHERE file_path = ?
            ORDER BY ts_ms DESC
            """,
            (fpath,),
        ).fetchall()
        req_count = len(ev_rows)
        tot_tok = 0
        out_tok_sum = 0
        cost_usd = 0.0
        timed_out = 0
        timed_ms = 0
        timed_n = 0
        latest_model = str(model or "")
        for evr in ev_rows:
            mdl = str(evr[0] or latest_model)
            if not latest_model and mdl:
                latest_model = mdl
            if mdl not in pricing_memo:
                pricing_memo[mdl] = resolve_model_pricing(mdl, custom_models)
            rates, _ = pricing_memo[mdl]
            i_t, o_t, cr_t, cw_t, d_ms = int(evr[1]), int(evr[2]), int(evr[3]), int(evr[4]), int(evr[5])
            p_cost = float(evr[6]) if evr[6] is not None else None
            tot_tok += i_t + o_t + cr_t + cw_t
            out_tok_sum += o_t
            cost_usd += compute_cost_usd(i_t, o_t, cr_t, cw_t, rates, p_cost)
            if timed_n < 8 and d_ms >= MIN_VALID_TURN_MS and o_t >= MIN_TPS_OUTPUT_TOKENS:
                timed_out += o_t
                timed_ms += d_ms
                timed_n += 1

        recent_tps = compute_effective_tps(timed_out, timed_ms) if timed_n > 0 else None
        eff_ws_id = str(ws_id or "unbound")
        eff_ws_label = str(ws_label or "Unbound workspace")
        if ag_info and ag_info["workspaceLabel"] and eff_ws_id == "unbound":
            eff_ws_id = ag_info["workspaceId"]
            eff_ws_label = ag_info["workspaceLabel"]

        eff_title = (
            (ag_info["title"] if ag_info and ag_info["title"] else "")
            or codex_titles.get(sid_s, "")
            or str(title or "").strip()
            or sid_s
        )

        sessions_by_id[sid_s] = {
            "sessionId": sid_s,
            "agent": str(agent),
            "agentLabel": AGENT_LABELS.get(str(agent), str(agent)),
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

    # Include active Antigravity conversations that haven't logged a token event yet
    for cid in active_ag_ids:
        if cid in sessions_by_id:
            continue
        info = ag_meta[cid]
        mod_ms = info["lastModifiedMs"] or now_ms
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
            "ageSeconds": max(0, int((now_ms - mod_ms) // 1000)),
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
    tps_vals = [float(s["recentTps"]) for s in (running or items) if s["recentTps"] is not None]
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
    rows = conn.execute(
        "SELECT rate_limit_json FROM scanned_files WHERE agent = 'codex' AND rate_limit_json != ''"
    ).fetchall()
    latest: Optional[Dict[str, Any]] = None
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
) -> List[Dict[str, Any]]:
    names = set(DEFAULT_MODEL_PRICING.keys()) | set(custom_models.keys()) | {m for m in observed_models if m}
    out: List[Dict[str, Any]] = []
    for name in sorted(names):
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
    """Aggregate 53-week daily heatmap directly from SQLite rows without per-event dict allocation."""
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

    clauses = ["ts_ms >= ?"]
    params: List[Any] = [hm_start_ms]
    if agent:
        clauses.append("agent = ?")
        params.append(agent)
    if model:
        clauses.append("model = ?")
        params.append(model)
    if workspace:
        clauses.append("(workspace_id = ? OR workspace_label = ?)")
        params.extend([workspace, workspace])

    sql = f"""
        SELECT ts_ms, model, input_tokens, output_tokens, cache_read_tokens,
               cache_write_tokens, provider_cost_usd
        FROM usage_events
        WHERE {' AND '.join(clauses)}
        ORDER BY ts_ms DESC
    """
    pricing_memo: Dict[str, Tuple[float, float, float, float]] = {}
    for ts_ms, mdl_raw, in_t, out_t, cr_t, cw_t, prov_raw in conn.execute(sql, params):
        ds, _ = _ms_to_local_day_hour(int(ts_ms))
        cell = by_day.get(ds)
        if cell is None:
            continue
        mdl = str(mdl_raw)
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
        i_v, o_v, cr_v, cw_v = int(in_t), int(out_t), int(cr_t), int(cw_t)
        prov_cost = float(prov_raw) if prov_raw is not None else None
        if prov_cost is not None and prov_cost > 0.0:
            cost = prov_cost
        else:
            cost = ((i_v * rates[0]) + (o_v * rates[1]) + (cr_v * rates[2]) + (cw_v * rates[3])) / 1_000_000.0
        cell["requests"] += 1
        cell["inputTokens"] += i_v
        cell["outputTokens"] += o_v
        cell["cacheReadTokens"] += cr_v
        cell["cacheWriteTokens"] += cw_v
        cell["totalTokens"] += i_v + o_v + cr_v + cw_v
        cell["costUsd"] += cost

    out: List[Dict[str, Any]] = []
    for ds in sorted(by_day.keys()):
        c = by_day[ds]
        c["costUsd"] = round(c["costUsd"], 6)
        c["cacheHitRate"] = compute_cache_hit_rate(c["inputTokens"], c["cacheWriteTokens"], c["cacheReadTokens"])
        out.append(c)
    return out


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
    cache_stats = sync_usage_index(home, agent_lens_home=agent_lens_home, force=force_refresh)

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
    db_sig = _sqlite_db_stat_sig(db_path)
    pricing_sig = _optional_file_stat_sig(_pricing_config_path(home))
    ag_sigs = _ag_summaries_stat_sigs(home)
    q_cache_key: Optional[Tuple[Any, ...]] = None
    if db_sig is not None:
        q_cache_key = (
            "dashboard",
            os.path.realpath(str(home)),
            db_sig,
            pricing_sig,
            rk,
            resolved_start,
            resolved_end,
            granularity,
            now_local.hour if rk == "24h" else 0,
            agent_f,
            model_f,
            ws_f,
            lim,
            off,
        )
        if not force_refresh:
            with _USAGE_QUERY_CACHE_LOCK:
                cached_entry = _USAGE_QUERY_CACHE.get(q_cache_key)
            if cached_entry is not None:
                cached_ag_sigs, cached = cached_entry
                res_copy = dict(cached)
                if cached_ag_sigs != ag_sigs:
                    pricing_cfg_live = load_pricing_config(home)
                    conn_live = _open_cache_db(agent_lens_home)
                    try:
                        live_sessions_new, live_summary_new = _build_live_sessions(
                            conn_live, home, now_ms, pricing_cfg_live["customModels"]
                        )
                    finally:
                        conn_live.close()
                    res_copy["liveSessions"] = live_sessions_new
                    res_copy["liveSummary"] = live_summary_new
                    with _USAGE_QUERY_CACHE_LOCK:
                        _USAGE_QUERY_CACHE[q_cache_key] = (ag_sigs, res_copy)
                res_copy["scannedAt"] = now_scanned_at()
                res_copy["cacheStats"] = {
                    **cached["cacheStats"],
                    **cache_stats,
                    "filesTotal": cached["cacheStats"]["filesTotal"],
                }
                return res_copy

    pricing_cfg = load_pricing_config(home)
    custom_models = pricing_cfg["customModels"]

    conn = _open_cache_db(agent_lens_home)
    try:
        all_models = [str(r[0]) for r in conn.execute("SELECT DISTINCT model FROM usage_events ORDER BY model").fetchall()]
        all_workspaces = [
            {"id": str(r[0]), "label": str(r[1])}
            for r in conn.execute(
                "SELECT workspace_id, MAX(workspace_label) FROM usage_events GROUP BY workspace_id ORDER BY MAX(workspace_label)"
            ).fetchall()
        ]
        total_events_db = int(conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0])
        total_files_db = int(conn.execute("SELECT COUNT(*) FROM scanned_files").fetchone()[0])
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

        if start_ms is None and end_ms is None:
            window_events = _query_raw_events(
                conn,
                start_ms=None,
                end_ms=None,
                agent=agent_f,
                model=model_f,
                workspace=ws_f,
                custom_models=custom_models,
            )
            heatmap = _build_heatmap_53w(
                [ev for ev in window_events if ev["tsMs"] >= hm_start_ms],
                now_local.date(),
            )
            today_events = [ev for ev in window_events if ev["tsMs"] >= today_start_ms]
            block_events = window_events
        else:
            need_extra_blocks = rk not in ("7d", "14d", "30d", "all", "custom")
            query_start = start_ms
            if query_start is not None:
                query_start = min(query_start, today_start_ms)
                if need_extra_blocks:
                    query_start = min(query_start, seven_day_ms)
            query_end = None if (end_ms is not None and end_ms < now_ms) else end_ms
            fetched_events = _query_raw_events(
                conn,
                start_ms=query_start,
                end_ms=query_end,
                agent=agent_f,
                model=model_f,
                workspace=ws_f,
                custom_models=custom_models,
            )
            window_events = [
                ev
                for ev in fetched_events
                if (start_ms is None or ev["tsMs"] >= start_ms)
                and (end_ms is None or ev["tsMs"] < end_ms)
            ]
            today_events = [ev for ev in fetched_events if ev["tsMs"] >= today_start_ms]
            block_events = (
                window_events
                if not need_extra_blocks
                else [ev for ev in fetched_events if ev["tsMs"] >= seven_day_ms]
            )
            hm_disk_key = f"{os.path.realpath(str(db_path))}|{now_local.date().isoformat()}|{agent_f}|{model_f}|{ws_f}"
            hm_stat_sig = (db_sig, pricing_sig) if db_sig is not None else None
            use_hm_disk = bool(hm_stat_sig is not None and not force_refresh and is_path_under_home(db_path, home))
            hm_cached = (
                cache_get(home, "usage_hm53w", "v1", hm_disk_key, hm_stat_sig)
                if use_hm_disk
                else None
            )
            if isinstance(hm_cached, list):
                heatmap = hm_cached
            else:
                heatmap = _query_heatmap_53w_direct(
                    conn,
                    hm_start_ms=hm_start_ms,
                    agent=agent_f,
                    model=model_f,
                    workspace=ws_f,
                    custom_models=custom_models,
                    today_date=now_local.date(),
                )
                if hm_stat_sig is not None and is_path_under_home(db_path, home):
                    cache_put(home, "usage_hm53w", "v1", hm_disk_key, hm_stat_sig, heatmap)

        today_sum = _aggregate_summary(today_events)
        active_block, blocks = _build_5h_blocks(block_events, now_ms)
        quotas = _load_codex_quotas(conn, now_ms)
        live_sessions, live_summary = _build_live_sessions(conn, home, now_ms, custom_models)
    finally:
        conn.close()

    summary = _aggregate_summary(window_events)
    summary["todayCostUsd"] = today_sum["totalCostUsd"]
    summary["todayTokens"] = today_sum["totalTokens"]
    summary["todayRequests"] = today_sum["totalRequests"]

    trend_start = resolved_start
    if rk == "all" and window_events:
        earliest_ms = min(ev["tsMs"] for ev in window_events)
        earliest_day, _ = _ms_to_local_day_hour(earliest_ms)
        trend_start = max(resolved_start, earliest_day)

    trends = _build_trends(window_events, granularity, trend_start, resolved_end, now_local, rk)
    by_model, by_agent, by_workspace = _aggregate_breakdowns(
        window_events, summary["totalCostUsd"], summary["totalTokens"]
    )

    page_items = []
    for ev in window_events[off : off + lim]:
        page_items.append(
            {
                "id": ev["id"],
                "tsIso": ts_to_iso(ev["tsMs"] / 1000.0),
                "tsMs": ev["tsMs"],
                "agent": ev["agent"],
                "agentLabel": AGENT_LABELS.get(ev["agent"], ev["agent"]),
                "model": ev["model"],
                "sessionId": ev["sessionId"],
                "workspaceId": ev["workspaceId"],
                "workspaceLabel": ev["workspaceLabel"],
                "inputTokens": ev["inputTokens"],
                "outputTokens": ev["outputTokens"],
                "cacheReadTokens": ev["cacheReadTokens"],
                "cacheWriteTokens": ev["cacheWriteTokens"],
                "reasoningTokens": ev["reasoningTokens"],
                "durationMs": ev["durationMs"],
                "effectiveTps": ev["effectiveTps"],
                "totalTokens": ev["totalTokens"],
                "cacheHitRate": compute_cache_hit_rate(
                    ev["inputTokens"], ev["cacheWriteTokens"], ev["cacheReadTokens"]
                ),
                "costUsd": round(ev["costUsd"], 6),
                "sourceKind": ev["sourceKind"],
                "pricingMatch": ev["pricingMatch"],
            }
        )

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
        "pricingCatalog": _build_pricing_catalog(all_models, custom_models),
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
            "total": len(window_events),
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
    post_db_sig = _sqlite_db_stat_sig(db_path)
    if post_db_sig is not None:
        store_key = (
            "dashboard",
            os.path.realpath(str(home)),
            post_db_sig,
            pricing_sig,
            rk,
            resolved_start,
            resolved_end,
            granularity,
            now_local.hour if rk == "24h" else 0,
            agent_f,
            model_f,
            ws_f,
            lim,
            off,
        )
        with _USAGE_QUERY_CACHE_LOCK:
            if len(_USAGE_QUERY_CACHE) >= _MAX_USAGE_QUERY_CACHE:
                _USAGE_QUERY_CACHE.pop(next(iter(_USAGE_QUERY_CACHE)), None)
            _USAGE_QUERY_CACHE[store_key] = (ag_sigs, payload)
    return dict(payload)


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

    sync_usage_index(home, agent_lens_home=agent_lens_home, force=False)
    pricing_cfg = load_pricing_config(home)
    now_local = datetime.now().astimezone()
    start_ms = int(datetime(d0.year, d0.month, d0.day, tzinfo=now_local.tzinfo).timestamp() * 1000)
    end_ms = int((datetime(d1.year, d1.month, d1.day, tzinfo=now_local.tzinfo) + timedelta(days=1)).timestamp() * 1000)

    agent_f = agent.strip().lower() if agent.strip().lower() in AGENT_LABELS else ""
    conn = _open_cache_db(agent_lens_home)
    try:
        events = _query_raw_events(
            conn,
            start_ms=start_ms,
            end_ms=end_ms,
            agent=agent_f,
            model=model.strip(),
            workspace=workspace.strip(),
            custom_models=pricing_cfg["customModels"],
        )
    finally:
        conn.close()

    granularity = "hour" if d0 == d1 else "day"
    summary = _aggregate_summary(events)
    trends = _build_trends(events, granularity, d0.isoformat(), d1.isoformat(), now_local, "custom")
    by_model, by_agent, _ = _aggregate_breakdowns(events, summary["totalCostUsd"], summary["totalTokens"])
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
    cache_stats = sync_usage_index(home, agent_lens_home=agent_lens_home, force=force_refresh)

    now_local = datetime.now().astimezone()
    now_ms = int(now_local.timestamp() * 1000)
    today = now_local.date()

    db_path = resolve_agent_lens_home(agent_lens_home) / "usage_cache_v1.sqlite"
    db_sig = _sqlite_db_stat_sig(db_path)
    pricing_sig = _optional_file_stat_sig(_pricing_config_path(home))
    ag_sigs = _ag_summaries_stat_sigs(home)
    if db_sig is not None and not force_refresh:
        sum_key = (
            "summary",
            os.path.realpath(str(home)),
            db_sig,
            pricing_sig,
            today.isoformat(),
        )
        with _USAGE_QUERY_CACHE_LOCK:
            cached_sum_entry = _USAGE_QUERY_CACHE.get(sum_key)
        if cached_sum_entry is not None:
            cached_ag_sigs, cached_sum = cached_sum_entry
            res_copy = dict(cached_sum)
            if cached_ag_sigs != ag_sigs:
                pricing_cfg_live = load_pricing_config(home)
                conn_live = _open_cache_db(agent_lens_home)
                try:
                    live_sessions_new, live_summary_new = _build_live_sessions(
                        conn_live, home, now_ms, pricing_cfg_live["customModels"]
                    )
                finally:
                    conn_live.close()
                res_copy["liveSessions"] = live_sessions_new
                res_copy["liveSummary"] = live_summary_new
                with _USAGE_QUERY_CACHE_LOCK:
                    _USAGE_QUERY_CACHE[sum_key] = (ag_sigs, res_copy)
            res_copy["scannedAt"] = now_scanned_at()
            res_copy["cacheStats"] = cache_stats
            return res_copy

    pricing_cfg = load_pricing_config(home)
    start_30d = datetime((today - timedelta(days=29)).year, (today - timedelta(days=29)).month, (today - timedelta(days=29)).day, tzinfo=now_local.tzinfo)
    start_7d = datetime((today - timedelta(days=6)).year, (today - timedelta(days=6)).month, (today - timedelta(days=6)).day, tzinfo=now_local.tzinfo)
    start_today = datetime(today.year, today.month, today.day, tzinfo=now_local.tzinfo)

    ms_30d = int(start_30d.timestamp() * 1000)
    ms_7d = int(start_7d.timestamp() * 1000)
    ms_today = int(start_today.timestamp() * 1000)

    conn = _open_cache_db(agent_lens_home)
    try:
        ev_30d = _query_raw_events(conn, start_ms=ms_30d, custom_models=pricing_cfg["customModels"])
        quotas = _load_codex_quotas(conn, now_ms)
        live_sessions, live_summary = _build_live_sessions(conn, home, now_ms, pricing_cfg["customModels"])
    finally:
        conn.close()

    ev_7d = [ev for ev in ev_30d if ev["tsMs"] >= ms_7d]
    ev_today = [ev for ev in ev_7d if ev["tsMs"] >= ms_today]

    sum_today = _aggregate_summary(ev_today)
    sum_7d = _aggregate_summary(ev_7d)
    sum_30d = _aggregate_summary(ev_30d)

    models_today, agents_today, _ = _aggregate_breakdowns(ev_today, sum_today["totalCostUsd"], sum_today["totalTokens"])
    models_7d, agents_7d, _ = _aggregate_breakdowns(ev_7d, sum_7d["totalCostUsd"], sum_7d["totalTokens"])
    models_30d, agents_30d, _ = _aggregate_breakdowns(ev_30d, sum_30d["totalCostUsd"], sum_30d["totalTokens"])

    daily_7 = _build_trends(ev_7d, "day", (today - timedelta(days=6)).isoformat(), today.isoformat(), now_local, "7d")
    active_block, blocks = _build_5h_blocks(ev_7d, now_ms)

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
        "recentBlocksCount": len(blocks),
        "daily7": [
            {"date": d["bucket"], "label": d["label"], "tokens": d["totalTokens"], "costUsd": d["costUsd"], "requests": d["requests"]}
            for d in daily_7
        ],
        "byAgentToday": agents_today,
        "byAgent7d": agents_7d,
        "byAgent30d": agents_30d,
        "topModelsToday": models_today[:5],
        "topModels7d": models_7d[:5],
        "topModels30d": models_30d[:5],
    }
    post_db_sig = _sqlite_db_stat_sig(db_path)
    if post_db_sig is not None:
        store_sum_key = (
            "summary",
            os.path.realpath(str(home)),
            post_db_sig,
            pricing_sig,
            today.isoformat(),
        )
        with _USAGE_QUERY_CACHE_LOCK:
            if len(_USAGE_QUERY_CACHE) >= _MAX_USAGE_QUERY_CACHE:
                _USAGE_QUERY_CACHE.pop(next(iter(_USAGE_QUERY_CACHE)), None)
            _USAGE_QUERY_CACHE[store_sum_key] = (ag_sigs, payload)
    return dict(payload)


def _main(argv: Optional[Sequence[str]] = None) -> int:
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
