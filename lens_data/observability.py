"""Local-first structured logging, request tracing, telemetry ingestion, and diagnostic export."""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import json
import logging
import math
import os
import pathlib
import platform
import re
import secrets
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from .runtime_map import API_GROUPS, classify_api_group

SCHEMA_VERSION = 1
MAX_RAW_SANITIZE_CHARS = 65536
MAX_RECORD_BYTES = 8192
MAX_EXPORT_BYTES = 2_097_152
MAX_EXPORT_TAIL_BYTES = 512 * 1024
MAX_SPANS_PER_REQUEST = 32
MAX_SERVER_TIMING_ENTRIES = 8
MAX_ROUTE_TEMPLATES = 64
MAX_TELEMETRY_BATCH_EVENTS = 50
TELEMETRY_RATE_LIMIT_PER_MIN = 500
TELEMETRY_RATE_WINDOW_SEC = 60.0
MAX_RECENT_TRACES = 100
SUMMARY_RECENT_TRACES = 20
MAX_RECENT_CLIENT_ERRORS = 20
MAX_WEB_VITAL_SAMPLES = 128

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SPAN_TOKEN_RE = re.compile(r"[^a-z0-9_.-]+")
_SPAN_SAFE_RE = re.compile(r"^[a-z0-9_.-]{1,48}$")
_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CLIENT_SESSION_RE = re.compile(r"^cs_[A-Za-z0-9_-]{8,48}$")
_SHORT_TOKEN_RE = re.compile(r"^[a-z0-9_.:-]{1,48}$")
_ERROR_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
_VIEWPORT_RE = re.compile(r"^[a-z0-9_-]{1,24}$")
_OVERVIEW_MODE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

_OBS_IPV4_RE = re.compile(
    r"(?<![0-9])((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3})(?![0-9])"
)
_STD_UNIX_HOME_RE = re.compile(r"(?i)^/(?:Users|home)/[^/]+$")
_STD_WIN_HOME_RE = re.compile(r"(?i)^[A-Za-z]:[\\/]Users[\\/][^\\/]+$")
_CONTAINER_WIN_RE = re.compile(r"(?i)^[A-Za-z]:(?:[\\/]+(?:users)?)?$")
_WIN_HOME_GENERIC_RE = re.compile(r"(?i)[A-Za-z]:(?:\\+|/)Users(?:\\+|/)(?:(?![A-Za-z]:(?:\\+|/))[^\\/\r\n])+")
_UNIX_HOME_GENERIC_RE = re.compile(r"(?i)/+(?:Users|home)/+[^/\r\n]+")

_EMAIL_LOCAL_EXTRA = frozenset("._%+-'")
_EMAIL_HOST_EXTRA = frozenset(".-")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {token}")


def _write_all_fd(fd: int, data: bytes) -> int:
    view = memoryview(data)
    total = 0
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("Short write to file descriptor")
        total += written
        view = view[written:]
    return total


def _strip_lone_surrogates(text: str) -> str:
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", errors="replace").decode("utf-8")


def _is_safe_identifier(raw: str, pattern: re.Pattern[str]) -> bool:
    if not pattern.fullmatch(raw):
        return False
    if "." in raw:
        for m in _OBS_IPV4_RE.finditer(raw):
            if m.group(1) != "127.0.0.1":
                return False
    from .schema import scrub_sensitive_text

    if scrub_sensitive_text(raw) != raw:
        return False
    for prefix in ("cs_", "req_"):
        if raw.startswith(prefix) and len(raw) > len(prefix):
            tail = raw[len(prefix) :]
            if scrub_sensitive_text(tail) != tail:
                return False
    return True

_LEVEL_NUMBERS: Dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}

_DEBUG_POLLING_ROUTES = frozenset({
    "/api/health",
    "/api/architecture",
    "/api/observability/summary",
    "/static",
    "/",
})

_EXACT_API_ROUTES = frozenset({
    "/api/health",
    "/api/architecture",
    "/api/recent-work",
    "/api/recent-work/session",
    "/api/replay",
    "/api/replay/links",
    "/api/replay/source",
    "/api/conversations",
    "/api/conversations/sync",
    "/api/conversations/compactions",
    "/api/conversations/recap",
    "/api/answers/session",
    "/api/activity",
    "/api/activity/preview",
    "/api/activity/failures",
    "/api/usage",
    "/api/usage/day",
    "/api/usage/summary",
    "/api/usage/pricing",
    "/api/checkup",
    "/api/checkup/run",
    "/api/checkup/suppress",
    "/api/checkup/unsuppress",
    "/api/checkup/handoff",
    "/api/attention",
    "/api/attention/ignore",
    "/api/postmortem/draft",
    "/api/observer/status",
    "/api/observer/install",
    "/api/observer/uninstall",
    "/api/observer/consume",
    "/api/bridge/capabilities",
    "/api/bridge/snapshot",
    "/api/bridge/focus",
    "/api/snapshot",
    "/api/manage/inventory",
    "/api/manage/usage-telemetry",
    "/api/skills/inspect",
    "/api/skills/install",
    "/api/skills/mounts",
    "/api/skills/sync-copies",
    "/api/skills/uninstall",
    "/api/skills/check-update",
    "/api/skills/update",
    "/api/hooks/save",
    "/api/rules/save",
    "/api/health/fix",
    "/api/health/fix-batch",
    "/api/bundle/export",
    "/api/bundle/import",
    "/api/workspace-artifacts",
    "/api/preview",
    "/api/observability/summary",
    "/api/observability/export",
    "/api/observability/events",
    "/api/observability/settings",
    "/api/matters",
    "/api/matters/learning",
    "/api/matters/playbooks",
    "/api/matters/discover",
    "/api/matters/import",
    "/api/intake",
})

_MATTER_GOAL_ACTIONS = frozenset({
    "goal",
    "goal-enable",
    "goal-bind",
    "goal-save",
    "goal-unbind",
    "side-effects",
    "side-effects-decide",
})

_ALLOWED_UI_ACTIONS = frozenset({
    "ask_submit",
    "theme_change",
    "locale_change",
    "checkup_run",
    "checkup_probe",
    "bundle_export",
    "diagnostics_export",
    "telemetry_toggle",
    "log_level_change",
    "session_open",
    "matter_open",
    "replay_open",
    "intake_open",
    "guide_mode_change",
})

_ALLOWED_WEB_VITALS = frozenset({"CLS", "FCP", "INP", "LCP", "TTFB"})
_ALLOWED_VITAL_RATINGS = frozenset({"good", "needs-improvement", "poor"})
_ALLOWED_ERROR_SOURCES = frozenset({"window.error", "unhandledrejection", "error_boundary"})
_ALLOWED_LOCALES = frozenset({"en", "zh-CN"})
_ALLOWED_THEMES = frozenset({"paper", "dark-film"})
_ALLOWED_TELEMETRY_EVENTS = frozenset({
    "ui.app_boot",
    "ui.route_view",
    "ui.action",
    "ui.web_vital",
    "ui.error",
    "ui.api_error",
    "ui.slow_interaction",
})

_ALLOWED_LOG_RECORD_KEYS = frozenset({
    "schemaVersion",
    "ts",
    "tsMs",
    "level",
    "logger",
    "event",
    "message",
    "pid",
    "requestId",
    "traceId",
    "spanId",
    "parentSpanId",
    "method",
    "route",
    "routeGroup",
    "status",
    "durationMs",
    "bytesOut",
    "slow",
    "errorCode",
    "exceptionType",
})

_ALLOWED_TRACE_RECORD_KEYS = frozenset({
    "schemaVersion",
    "ts",
    "tsMs",
    "requestId",
    "traceId",
    "spanId",
    "parentSpanId",
    "method",
    "route",
    "routeGroup",
    "status",
    "durationMs",
    "reason",
    "errorCode",
    "spans",
})

_ALLOWED_SPAN_RECORD_KEYS = frozenset({
    "spanId",
    "parentSpanId",
    "name",
    "offsetMs",
    "durationMs",
    "status",
})

_ALLOWED_TELEMETRY_RECORD_KEYS = frozenset({
    "schemaVersion",
    "ts",
    "tsMs",
    "clientSessionId",
    "locale",
    "theme",
    "event",
    "route",
    "requestId",
    "traceId",
    "props",
})

_CURRENT_TRACE_CTX: contextvars.ContextVar[Optional["RequestTraceContext"]] = contextvars.ContextVar(
    "backread_request_trace_ctx",
    default=None,
)


def _utc_iso_ms(ts_ms: Optional[int] = None) -> Tuple[str, int]:
    now_ms = int(round(time.time() * 1000)) if ts_ms is None else int(ts_ms)
    sec, ms = divmod(now_ms, 1000)
    t_utc = dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc)
    return f"{t_utc.strftime('%Y-%m-%dT%H:%M:%S')}.{ms:03d}Z", now_ms


def _mask_ipv4_non_loopback(text: str) -> str:
    if "." not in text:
        return text
    return _OBS_IPV4_RE.sub(lambda m: m.group(1) if m.group(1) == "127.0.0.1" else "<REDACTED_IP>", text)


def _is_email_local_char(ch: str) -> bool:
    return ch.isalnum() or ch in _EMAIL_LOCAL_EXTRA


def _is_email_host_char(ch: str) -> bool:
    return ch.isalnum() or ch in _EMAIL_HOST_EXTRA


def _mask_email_linear(text: str) -> str:
    """Strictly O(N) single-pass scanner replacing user@host (Unicode, IPv4, single-label) with <REDACTED_EMAIL>."""
    if "@" not in text:
        return text
    n = len(text)
    out_parts: List[str] = []
    emit_pos = 0
    cursor = 0
    min_left = 0
    redacted_ip_tag = "<REDACTED_IP>"
    while cursor < n:
        at = text.find("@", cursor)
        if at < 0:
            break
        left = at
        while left > min_left and _is_email_local_char(text[left - 1]):
            left -= 1
        while left < at and text[left] == "'":
            left += 1
        if left < at and text.startswith(redacted_ip_tag, at + 1):
            right = at + 1 + len(redacted_ip_tag)
            out_parts.append(text[emit_pos:left])
            out_parts.append("<REDACTED_EMAIL>")
            emit_pos = right
            cursor = right
            min_left = right
            continue
        right = at + 1
        while right < n and _is_email_host_char(text[right]):
            right += 1
        while right > at + 1 and text[right - 1] == ".":
            right -= 1
        host_part = text[at + 1 : right]
        if left < at and right > at + 1 and any(ch.isalnum() for ch in host_part):
            out_parts.append(text[emit_pos:left])
            out_parts.append("<REDACTED_EMAIL>")
            emit_pos = right
            cursor = right
            min_left = right
        else:
            cursor = at + 1
            min_left = at + 1
    if not out_parts:
        return text
    out_parts.append(text[emit_pos:])
    return "".join(out_parts)


def _is_container_home(raw_home: str) -> bool:
    stripped = raw_home.strip()
    if not stripped:
        return True
    no_trail = stripped.rstrip("/\\")
    if not no_trail:
        return True
    low = no_trail.lower()
    if low in ("/users", "/home"):
        return True
    if _CONTAINER_WIN_RE.fullmatch(stripped):
        return True
    return False


def _collapse_home_candidate(text: str, raw_home: str) -> str:
    if _is_container_home(raw_home):
        return text
    cand = raw_home.rstrip("/\\")
    if not cand:
        return text
    if _STD_UNIX_HOME_RE.fullmatch(cand):
        return re.sub(re.escape(cand) + r"(?=[/\r\n]|$)", "~", text)
    if _STD_WIN_HOME_RE.fullmatch(cand):
        return re.sub(re.escape(cand) + r"(?=[\\/\r\n]|$)", "~", text, flags=re.IGNORECASE)
    # Custom non-container home path: collapse exact match at safe boundary (including :line/port)
    return re.sub(re.escape(cand) + r"(?=[\\/\r\n\s'\"<>|;,)\]}:]|$)", "~", text)


def _mask_home_paths(text: str, home_dir: Optional[pathlib.Path] = None) -> str:
    out = text
    if home_dir is not None:
        raw_str = str(home_dir)
        candidates: List[str] = []
        seen: set[str] = set()
        raw_variants = [raw_str, raw_str.replace("\\", "/")]
        if "\\" in raw_str:
            raw_variants.append(raw_str.replace("\\", "\\\\"))
        for cand in raw_variants:
            norm = cand.rstrip("/\\")
            if norm and norm not in seen:
                seen.add(norm)
                candidates.append(norm)
        # Longest candidate first so more specific prefixes collapse cleanly
        candidates.sort(key=len, reverse=True)
        for cand in candidates:
            if cand in out or (len(cand) >= 2 and cand[1] == ":" and cand.lower() in out.lower()):
                out = _collapse_home_candidate(out, cand)
    low_out = out.lower()
    if "users" in low_out and (":" in out):
        out = _WIN_HOME_GENERIC_RE.sub("<REDACTED_HOME>", out)
        low_out = out.lower()
    if "/" in out and ("users/" in low_out or "home/" in low_out):
        out = _UNIX_HOME_GENERIC_RE.sub("/<REDACTED_HOME>", out)
    return out


def _truncate_at_whitespace(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    budget = max_len - 3
    if text[budget].isspace():
        prefix = text[:budget].rstrip()
        return f"{prefix}..." if prefix else "..."
    ws = -1
    for idx in range(budget - 1, 0, -1):
        if text[idx].isspace():
            ws = idx
            break
    if ws > 0:
        prefix = text[:ws].rstrip()
        if prefix:
            return f"{prefix}..."
    # Single continuous token longer than budget: drop partial unclosed redaction tag if present
    prefix = text[:budget]
    open_lt = prefix.rfind("<")
    if open_lt >= 0 and ">" not in prefix[open_lt:] and text[open_lt:].startswith("<REDACTED_"):
        prefix = prefix[:open_lt].rstrip()
    return f"{prefix}..."


def sanitize_observability_text(
    text: Any,
    *,
    home_dir: Optional[pathlib.Path] = None,
    max_len: int = 1024,
) -> str:
    """Strictly O(N) fail-closed sanitizer for logs, traces, telemetry, and diagnostic exports."""
    if text is None:
        return ""
    raw = str(text)
    if not raw:
        return ""
    # Amendment A: hard O(1) DoS guard; never slice raw text before scrubbing
    if len(raw) > MAX_RAW_SANITIZE_CHARS:
        return "<REDACTED_OVERSIZED>"
    raw = _strip_lone_surrogates(raw)
    from .schema import scrub_sensitive_text

    out = scrub_sensitive_text(raw)
    out = _mask_email_linear(out)
    out = _mask_ipv4_non_loopback(out)
    out = _mask_home_paths(out, home_dir=home_dir)
    if "\r" in out or "\n" in out:
        out = out.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return _truncate_at_whitespace(out, max_len)


def normalize_api_route(raw_path: str) -> str:
    """Normalize any request path to a bounded, parameter-free route template."""
    s = str(raw_path or "/").strip()
    q_idx = s.find("?")
    if q_idx >= 0:
        s = s[:q_idx]
    h_idx = s.find("#")
    if h_idx >= 0:
        s = s[:h_idx]
    if not s:
        return "/"
    if not s.startswith("/"):
        s = "/" + s
    if len(s) > 1 and s.endswith("/"):
        s = s.rstrip("/") or "/"
    if not s.startswith("/api/"):
        return "/" if s == "/" else "/static"
    if s in _EXACT_API_ROUTES:
        return s
    if s.startswith("/api/sessions/"):
        return "/api/sessions/:id"
    if s.startswith("/api/matters/"):
        rest = s[len("/api/matters/") :]
        parts = [p for p in rest.split("/") if p]
        if len(parts) == 1:
            return "/api/matters/:code"
        if len(parts) == 2 and parts[1] in _MATTER_GOAL_ACTIONS:
            return "/api/matters/:code/:action"
        return "/api/matters/:code"
    if s.startswith("/api/intake/"):
        return "/api/intake/:action"
    return "/api/unknown"


def normalize_ui_route(raw_route: Any) -> str:
    """Normalize client UI routes (strip query/hash, map to bounded safe path)."""
    if not isinstance(raw_route, str):
        return "/"
    s = raw_route.strip()
    for sep in ("?", "#"):
        idx = s.find(sep)
        if idx >= 0:
            s = s[:idx]
    if not s or not s.startswith("/"):
        return "/"
    if s.startswith("/api/"):
        return normalize_api_route(s)
    parts = [p for p in s.split("/") if p]
    if not parts:
        return "/"
    head = parts[0].lower()
    if head in ("matters", "sessions", "manage", "guide"):
        return f"/{head}" if len(parts) == 1 else f"/{head}/:id"
    return "/other"


def parse_or_create_request_id(raw: Optional[str]) -> str:
    if isinstance(raw, str):
        cand = raw.strip()
        if _is_safe_identifier(cand, _REQUEST_ID_RE):
            return cand
    return f"req_{secrets.token_hex(8)}"


def parse_or_create_traceparent(raw: Optional[str]) -> Tuple[str, str, Optional[str], str]:
    """Parse W3C traceparent header or generate fresh trace/span IDs."""
    if isinstance(raw, str):
        cand = raw.strip().lower()
        m = _TRACEPARENT_RE.fullmatch(cand)
        if m is not None:
            trace_id, parent_span_id, _flags = m.groups()
            if trace_id != "0" * 32 and parent_span_id != "0" * 16:
                span_id = secrets.token_hex(8)
                return trace_id, span_id, parent_span_id, f"00-{trace_id}-{span_id}-01"
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    return trace_id, span_id, None, f"00-{trace_id}-{span_id}-01"


def _sanitize_span_name(name: str) -> str:
    cleaned = _SPAN_TOKEN_RE.sub("_", str(name or "span").strip().lower()).strip("._-")[:48]
    if not cleaned or not _is_safe_identifier(cleaned, _SPAN_SAFE_RE):
        return "span"
    return cleaned


@dataclass
class RequestTraceContext:
    request_id: str
    trace_id: str
    span_id: str
    parent_span_id: Optional[str]
    traceparent: str
    method: str
    route: str
    route_group: str
    started_mono: float
    started_wall_ms: int
    suppress_disk_write: bool = False
    owner_runtime: Optional["ObservabilityRuntime"] = None
    spans: List[Dict[str, Any]] = field(default_factory=list)
    _span_stack: List[str] = field(default_factory=list)

    def elapsed_ms(self) -> float:
        return round(max(0.0, (time.monotonic() - self.started_mono) * 1000.0), 1)


def get_current_trace_context() -> Optional[RequestTraceContext]:
    return _CURRENT_TRACE_CTX.get()


def begin_request_context(
    *,
    method: str,
    raw_path: str,
    request_id: Optional[str] = None,
    traceparent: Optional[str] = None,
    suppress_disk_write: bool = False,
    owner_runtime: Optional["ObservabilityRuntime"] = None,
) -> Tuple[RequestTraceContext, contextvars.Token[Optional[RequestTraceContext]]]:
    req_id = parse_or_create_request_id(request_id)
    trace_id, span_id, parent_span_id, out_tp = parse_or_create_traceparent(traceparent)
    route = normalize_api_route(raw_path)
    route_group, _area = classify_api_group(route if route.startswith("/api/") else "/api/service")
    ctx = RequestTraceContext(
        request_id=req_id,
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        traceparent=out_tp,
        method=str(method or "GET").upper(),
        route=route,
        route_group=route_group,
        started_mono=time.monotonic(),
        started_wall_ms=int(round(time.time() * 1000)),
        suppress_disk_write=bool(suppress_disk_write),
        owner_runtime=owner_runtime,
        _span_stack=[span_id],
    )
    token = _CURRENT_TRACE_CTX.set(ctx)
    return ctx, token


def end_request_context(token: contextvars.Token[Optional[RequestTraceContext]]) -> None:
    _CURRENT_TRACE_CTX.reset(token)


@contextlib.contextmanager
def trace_span(name: str, attrs: Optional[Mapping[str, Any]] = None) -> Iterator[None]:
    """Lightweight request-scoped span recorder; zero-overhead no-op outside active requests."""
    _ = attrs
    ctx = _CURRENT_TRACE_CTX.get()
    if ctx is None or len(ctx.spans) >= MAX_SPANS_PER_REQUEST:
        yield
        return
    span_id = secrets.token_hex(8)
    parent_id = ctx._span_stack[-1] if ctx._span_stack else ctx.span_id
    safe_name = _sanitize_span_name(name)
    start_m = time.monotonic()
    offset_ms = round(max(0.0, (start_m - ctx.started_mono) * 1000.0), 1)
    ctx._span_stack.append(span_id)
    status = "ok"
    try:
        yield
    except Exception:
        status = "error"
        raise
    finally:
        if ctx._span_stack and ctx._span_stack[-1] == span_id:
            ctx._span_stack.pop()
        if len(ctx.spans) < MAX_SPANS_PER_REQUEST:
            dur_ms = round(max(0.0, (time.monotonic() - start_m) * 1000.0), 1)
            ctx.spans.append({
                "spanId": span_id,
                "parentSpanId": parent_id,
                "name": safe_name,
                "offsetMs": offset_ms,
                "durationMs": dur_ms,
                "status": status,
            })


def format_server_timing(total_ms: float, spans: Sequence[Mapping[str, Any]]) -> str:
    """Format RFC-compatible Server-Timing header capped at 8 entries (total + up to 7 child spans)."""
    parts = [f"total;dur={max(0.0, float(total_ms)):.1f}"]
    max_children = MAX_SERVER_TIMING_ENTRIES - 1
    for sp in spans[:max_children]:
        sp_name = _sanitize_span_name(str(sp.get("name") or "span"))
        dur = max(0.0, float(sp.get("durationMs") or 0.0))
        parts.append(f"{sp_name};dur={dur:.1f}")
    return ", ".join(parts)


def _nearest_rank(sorted_vals: Sequence[float], pct: float) -> Optional[float]:
    n = len(sorted_vals)
    if n == 0:
        return None
    idx = max(0, min(n - 1, math.ceil(pct * n) - 1))
    return sorted_vals[idx]


def _extract_error_code(resp_body: bytes, status: int) -> Optional[str]:
    if status < 400 or not resp_body or len(resp_body) > 4096:
        return None
    try:
        parsed = json.loads(resp_body.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    err = parsed.get("error")
    if isinstance(err, str) and _is_safe_identifier(err.strip(), _ERROR_CODE_RE):
        return err.strip()
    return None


def _encode_capped_jsonl_line(record: Mapping[str, Any], *, max_bytes: int = MAX_RECORD_BYTES) -> bytes:
    """Encode a record to compact JSONL bytes capped at max_bytes (strict JSON, no NaN/Infinity)."""
    raw = (json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    trimmed = dict(record)
    if isinstance(trimmed.get("message"), str):
        trimmed["message"] = _truncate_at_whitespace(trimmed["message"], 256)
    if isinstance(trimmed.get("spans"), list):
        trimmed["spans"] = trimmed["spans"][:8]
    if isinstance(trimmed.get("props"), dict):
        trimmed["props"] = {k: v for k, v in list(trimmed["props"].items())[:6]}
    raw2 = (json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(raw2) <= max_bytes:
        return raw2
    # Final safety fallback guaranteed well under max_bytes
    minimal = {
        "schemaVersion": SCHEMA_VERSION,
        "ts": str(trimmed.get("ts") or ""),
        "tsMs": int(trimmed.get("tsMs") or 0),
        "event": str(trimmed.get("event") or "truncated")[:48],
        "message": "<REDACTED_OVERSIZED>",
    }
    return (json.dumps(minimal, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


class RotatingJsonlWriter:
    """Thread-safe size-rotating JSONL writer (0o700 dir, 0o600 files, zero fsync on request threads)."""

    def __init__(
        self,
        path: Optional[pathlib.Path],
        *,
        max_bytes: int,
        backup_count: int,
        enabled: bool,
        mock_only: bool,
    ) -> None:
        self._path = path
        self._max_bytes = max(65536, int(max_bytes))
        self._backup_count = max(1, min(20, int(backup_count)))
        self._enabled = bool(enabled) and (not bool(mock_only)) and (path is not None)
        self._mock_only = bool(mock_only)
        self._closed = False
        self._lock = threading.Lock()
        self._fd: Optional[int] = None
        self._size: int = 0
        self.write_errors: int = 0
        self._last_err_warn_mono: float = 0.0

    def configure(self, *, enabled: bool, max_bytes: int, backup_count: int) -> None:
        with self._lock:
            if self._closed:
                return
            self._max_bytes = max(65536, int(max_bytes))
            self._backup_count = max(1, min(20, int(backup_count)))
            new_enabled = bool(enabled) and (not self._mock_only) and (self._path is not None)
            if not new_enabled and self._fd is not None:
                self._close_locked()
            self._enabled = new_enabled

    def _close_locked(self) -> None:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                os.close(fd)
            except OSError:
                self.write_errors += 1

    def _note_write_error_locked(self, exc: OSError) -> None:
        self.write_errors += 1
        now = time.monotonic()
        if now - self._last_err_warn_mono >= 60.0:
            self._last_err_warn_mono = now
            try:
                sys.stderr.write(f"[backread] observability file write deferred: {type(exc).__name__}\n")
                sys.stderr.flush()
            except OSError:
                self.write_errors += 1

    def _open_locked(self) -> Optional[int]:
        if self._closed:
            return None
        if self._fd is not None:
            return self._fd
        if self._path is None or self._mock_only or not self._enabled:
            return None
        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        fd = os.open(str(self._path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.chmod(self._path, 0o600)
            st = os.fstat(fd)
        except OSError:
            try:
                os.close(fd)
            except OSError:
                self.write_errors += 1
            raise
        self._fd = fd
        self._size = int(st.st_size)
        return fd

    def _rotate_locked(self) -> None:
        if self._path is None:
            return
        self._close_locked()
        base = str(self._path)
        oldest = pathlib.Path(f"{base}.{self._backup_count}")
        if oldest.exists():
            oldest.unlink()
        for idx in range(self._backup_count - 1, 0, -1):
            src = pathlib.Path(f"{base}.{idx}")
            dst = pathlib.Path(f"{base}.{idx + 1}")
            if src.exists():
                os.replace(str(src), str(dst))
                os.chmod(dst, 0o600)
        if self._path.exists():
            first_bak = pathlib.Path(f"{base}.1")
            os.replace(base, str(first_bak))
            os.chmod(first_bak, 0o600)
        self._size = 0

    def write_line(self, line_bytes: bytes) -> bool:
        if self._closed or not self._enabled or self._mock_only or self._path is None:
            return False
        with self._lock:
            if self._closed or not self._enabled or self._mock_only or self._path is None:
                return False
            try:
                fd = self._open_locked()
                if fd is None:
                    return False
                if self._size > 0 and self._size + len(line_bytes) > self._max_bytes:
                    self._rotate_locked()
                    fd = self._open_locked()
                    if fd is None:
                        return False
                written = _write_all_fd(fd, line_bytes)
                self._size += written
                return True
            except OSError as exc:
                self._close_locked()
                self._note_write_error_locked(exc)
                return False

    def storage_bytes(self) -> int:
        if self._mock_only or self._path is None:
            return 0
        total = 0
        base = str(self._path)
        candidates = [self._path] + [pathlib.Path(f"{base}.{i}") for i in range(1, self._backup_count + 1)]
        for cand in candidates:
            try:
                total += int(os.stat(str(cand)).st_size)
            except OSError:
                continue
        return total

    def read_tail_records(self, limit: int, max_tail_bytes: int = MAX_EXPORT_TAIL_BYTES) -> Tuple[List[Dict[str, Any]], bool]:
        if self._mock_only or self._path is None or limit <= 0:
            return [], False
        with self._lock:
            try:
                st = os.stat(str(self._path))
            except OSError:
                return [], False
            size = int(st.st_size)
            if size <= 0:
                return [], False
            truncated = size > max_tail_bytes
            start_off = max(0, size - max_tail_bytes)
            try:
                with self._path.open("rb") as fh:
                    if start_off > 0:
                        fh.seek(start_off)
                    raw = fh.read(max_tail_bytes)
            except OSError:
                return [], False
        if start_off > 0:
            nl = raw.find(b"\n")
            raw = raw[nl + 1 :] if nl >= 0 else b""
        parsed: List[Dict[str, Any]] = []
        for raw_ln in raw.splitlines():
            if not raw_ln.strip():
                continue
            try:
                obj = json.loads(raw_ln.decode("utf-8", errors="replace"), parse_constant=_reject_json_constant)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                parsed.append(obj)
        if len(parsed) > limit:
            truncated = True
            parsed = parsed[-limit:]
        parsed.reverse()
        return parsed, truncated

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._close_locked()


class _GroupMetricsBucket:
    __slots__ = ("requests", "errors4xx", "errors5xx", "slow_requests", "samples")

    def __init__(self, maxlen: int) -> None:
        self.requests: int = 0
        self.errors4xx: int = 0
        self.errors5xx: int = 0
        self.slow_requests: int = 0
        self.samples: Deque[float] = deque(maxlen=maxlen)

    def record(self, status: int, duration_ms: float, slow: bool) -> None:
        self.requests += 1
        if 400 <= status < 500:
            self.errors4xx += 1
        elif status >= 500:
            self.errors5xx += 1
        if slow:
            self.slow_requests += 1
        self.samples.append(duration_ms)

    def to_dict(self) -> Dict[str, Any]:
        vals = sorted(self.samples)
        count = len(vals)
        if count == 0:
            return {
                "requests": self.requests,
                "errors4xx": self.errors4xx,
                "errors5xx": self.errors5xx,
                "slowRequests": self.slow_requests,
                "sampleCount": 0,
                "p50Ms": None,
                "p95Ms": None,
                "p99Ms": None,
                "avgMs": None,
                "maxMs": None,
            }
        return {
            "requests": self.requests,
            "errors4xx": self.errors4xx,
            "errors5xx": self.errors5xx,
            "slowRequests": self.slow_requests,
            "sampleCount": count,
            "p50Ms": round(_nearest_rank(vals, 0.50) or 0.0, 1),
            "p95Ms": round(_nearest_rank(vals, 0.95) or 0.0, 1),
            "p99Ms": round(_nearest_rank(vals, 0.99) or 0.0, 1),
            "avgMs": round(sum(vals) / count, 1),
            "maxMs": round(vals[-1], 1),
        }


class _RouteMetricsBucket:
    __slots__ = ("route", "group", "requests", "errors", "slow_requests", "samples")

    def __init__(self, route: str, group: str) -> None:
        self.route = route
        self.group = group
        self.requests: int = 0
        self.errors: int = 0
        self.slow_requests: int = 0
        self.samples: Deque[float] = deque(maxlen=256)

    def record(self, status: int, duration_ms: float, slow: bool) -> None:
        self.requests += 1
        if status >= 400:
            self.errors += 1
        if slow:
            self.slow_requests += 1
        self.samples.append(duration_ms)

    def to_dict(self) -> Dict[str, Any]:
        vals = sorted(self.samples)
        count = len(vals)
        return {
            "route": self.route,
            "group": self.group,
            "requests": self.requests,
            "errors": self.errors,
            "slowRequests": self.slow_requests,
            "sampleCount": count,
            "p50Ms": round(_nearest_rank(vals, 0.50) or 0.0, 1) if count else None,
            "p95Ms": round(_nearest_rank(vals, 0.95) or 0.0, 1) if count else None,
            "maxMs": round(vals[-1], 1) if count else None,
        }


class _WebVitalBucket:
    __slots__ = ("metric", "count", "latest", "rating", "samples")

    def __init__(self, metric: str) -> None:
        self.metric = metric
        self.count: int = 0
        self.latest: float = 0.0
        self.rating: str = "good"
        self.samples: Deque[float] = deque(maxlen=MAX_WEB_VITAL_SAMPLES)

    def record(self, value: float, rating: str) -> None:
        dec = 4 if self.metric == "CLS" else 1
        rounded = round(max(0.0, float(value)), dec)
        self.count += 1
        self.latest = rounded
        self.rating = rating
        self.samples.append(rounded)

    def to_dict(self) -> Dict[str, Any]:
        vals = sorted(self.samples)
        dec = 4 if self.metric == "CLS" else 1
        p75_raw = _nearest_rank(vals, 0.75)
        p75 = round(p75_raw, dec) if p75_raw is not None else self.latest
        return {
            "count": self.count,
            "latest": self.latest,
            "p75": p75,
            "rating": self.rating,
        }


class _GlobalLensLogBridge(logging.Handler):
    """Listener-scoped bridge for lens_data.* Python logger calls (prevents cross-listener leaks & restores level)."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._guard = threading.local()
        self._reg_lock = threading.Lock()
        self._runtimes: List["ObservabilityRuntime"] = []
        self._attached = False
        self._saved_logger_level: Optional[int] = None

    def register(self, runtime: "ObservabilityRuntime") -> None:
        with self._reg_lock:
            if runtime in self._runtimes:
                return
            self._runtimes.append(runtime)
            if not self._attached:
                logger = logging.getLogger("lens_data")
                self._saved_logger_level = logger.level
                if logger.level == logging.NOTSET or logger.level > logging.DEBUG:
                    logger.setLevel(logging.DEBUG)
                logger.addHandler(self)
                self._attached = True

    def unregister(self, runtime: "ObservabilityRuntime") -> None:
        with self._reg_lock:
            if runtime in self._runtimes:
                self._runtimes.remove(runtime)
            if not self._runtimes and self._attached:
                logger = logging.getLogger("lens_data")
                logger.removeHandler(self)
                if self._saved_logger_level is not None:
                    logger.setLevel(self._saved_logger_level)
                self._saved_logger_level = None
                self._attached = False

    def is_registered(self, runtime: "ObservabilityRuntime") -> bool:
        with self._reg_lock:
            return runtime in self._runtimes

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(self._guard, "active", False):
            return
        ctx = get_current_trace_context()
        if ctx is not None and ctx.suppress_disk_write:
            return
        target: Optional["ObservabilityRuntime"] = None
        if ctx is not None and ctx.owner_runtime is not None:
            cand = ctx.owner_runtime
            if cand.mock_only or cand._closed:
                return
            target = cand
        else:
            with self._reg_lock:
                for rt in reversed(self._runtimes):
                    if not rt.mock_only and not rt._closed:
                        target = rt
                        break
        if target is None or record.levelno < target.level_number:
            return
        self._guard.active = True
        try:
            target.emit_bridged_log_record(record)
        finally:
            self._guard.active = False


_GLOBAL_LOG_BRIDGE = _GlobalLensLogBridge()


def _safe_logs_display_dir(logs_dir: Optional[pathlib.Path], home_dir: pathlib.Path, *, mock_only: bool) -> str:
    if mock_only or logs_dir is None:
        return ""
    try:
        rel = logs_dir.resolve().relative_to(home_dir.resolve())
        return "~" if not rel.parts else f"~/{rel.as_posix()}"
    except (OSError, ValueError):
        return "$AGENT_LENS_HOME/logs"


class ObservabilityRuntime:
    """Per-listener observability coordinator (logging, tracing, metrics, local telemetry, export)."""

    def __init__(
        self,
        *,
        home_dir: pathlib.Path,
        agent_lens_home: Optional[pathlib.Path] = None,
        mock_only: bool = False,
        cli_overrides: Optional[Mapping[str, Any]] = None,
        environ: Optional[Mapping[str, str]] = None,
        attach_logger: bool = True,
    ) -> None:
        self.home_dir = pathlib.Path(home_dir).expanduser()
        self.agent_lens_home = agent_lens_home
        self.mock_only = bool(mock_only)
        self._cli_overrides: Dict[str, Any] = dict(cli_overrides or {})
        self._environ: Optional[Mapping[str, str]] = environ
        self.started_mono = time.monotonic()
        self._lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self._closed = False

        # Runtime settings (in mock_only mode, zero disk reads — never touch settings.json)
        self.log_level: str = "INFO"
        self.log_level_source: str = "default"
        self.level_number: int = logging.INFO
        self.log_to_file: bool = False
        self.log_to_stderr: bool = True
        self.log_format: str = "text"
        self.log_max_bytes: int = 5242880
        self.log_backup_count: int = 5
        self.slow_request_ms: int = 250
        self.slow_request_ms_source: str = "default"
        self.trace_max_bytes: int = 5242880
        self.trace_backup_count: int = 3
        self.telemetry_enabled: bool = False
        self.telemetry_source: str = "default"
        self.telemetry_max_bytes: int = 5242880
        self.telemetry_backup_count: int = 3

        self._logs_dir: Optional[pathlib.Path] = None
        if not self.mock_only:
            from .runtime_paths import resolve_agent_lens_home

            self._logs_dir = resolve_agent_lens_home(self.agent_lens_home) / "logs"

        self._load_effective_config_locked()

        self._logs_display_dir = _safe_logs_display_dir(self._logs_dir, self.home_dir, mock_only=self.mock_only)

        self._server_writer = RotatingJsonlWriter(
            (self._logs_dir / "server.jsonl") if self._logs_dir is not None else None,
            max_bytes=self.log_max_bytes,
            backup_count=self.log_backup_count,
            enabled=self.log_to_file,
            mock_only=self.mock_only,
        )
        self._trace_writer = RotatingJsonlWriter(
            (self._logs_dir / "traces.jsonl") if self._logs_dir is not None else None,
            max_bytes=self.trace_max_bytes,
            backup_count=self.trace_backup_count,
            enabled=self.log_to_file,
            mock_only=self.mock_only,
        )
        self._telemetry_writer = RotatingJsonlWriter(
            (self._logs_dir / "telemetry.jsonl") if self._logs_dir is not None else None,
            max_bytes=self.telemetry_max_bytes,
            backup_count=self.telemetry_backup_count,
            enabled=self.log_to_file,
            mock_only=self.mock_only,
        )

        # Metrics & bounded ring buffers
        self._overall_metrics = _GroupMetricsBucket(maxlen=1024)
        self._group_metrics: Dict[str, _GroupMetricsBucket] = {g: _GroupMetricsBucket(maxlen=512) for g in API_GROUPS}
        self._route_metrics: Dict[str, _RouteMetricsBucket] = {}
        self._recent_traces: Deque[Dict[str, Any]] = deque(maxlen=MAX_RECENT_TRACES)

        # Telemetry stats & listener-wide sliding 60s rate limiter
        self._telemetry_accepted_total: int = 0
        self._telemetry_dropped_total: int = 0
        self._telemetry_rate_limited_total: int = 0
        self._telemetry_by_event: Dict[str, int] = {}
        self._telemetry_error_total: int = 0
        self._telemetry_recent_errors: Deque[Dict[str, Any]] = deque(maxlen=MAX_RECENT_CLIENT_ERRORS)
        self._telemetry_web_vitals: Dict[str, _WebVitalBucket] = {}
        self._telemetry_rate_window: Deque[float] = deque()

        self._bridge_attached = False
        if attach_logger and not self.mock_only:
            self._attach_log_handler()

    def _load_effective_config_locked(self) -> None:
        if self.mock_only:
            from .settings import (
                DEFAULT_SETTINGS,
                normalize_log_format,
                normalize_log_level,
                parse_bool_setting,
            )

            env = os.environ if self._environ is None else self._environ
            cli = self._cli_overrides
            d_obs = DEFAULT_SETTINGS["observability"]

            cli_lvl = normalize_log_level(cli.get("log_level") if "log_level" in cli else cli.get("logLevel"))
            env_lvl = normalize_log_level(env.get("AGENT_LENS_LOG_LEVEL"))
            if cli_lvl is not None:
                self.log_level, self.log_level_source = cli_lvl, "cli"
            elif env_lvl is not None:
                self.log_level, self.log_level_source = env_lvl, "env"
            else:
                self.log_level, self.log_level_source = d_obs["logLevel"], "default"
            self.level_number = _LEVEL_NUMBERS.get(self.log_level, logging.INFO)

            self.log_to_file = False
            env_stderr = parse_bool_setting(env.get("AGENT_LENS_LOG_STDERR"))
            cli_stderr = parse_bool_setting(cli.get("log_to_stderr") if "log_to_stderr" in cli else cli.get("logToStderr"))
            self.log_to_stderr = cli_stderr if cli_stderr is not None else (env_stderr if env_stderr is not None else bool(d_obs["logToStderr"]))
            self.log_format = normalize_log_format(cli.get("log_format") or env.get("AGENT_LENS_LOG_FORMAT"))
            self.slow_request_ms = int(d_obs["slowRequestMs"])
            self.slow_request_ms_source = "default"
            self.telemetry_enabled = False
            self.telemetry_source = "default"
            return

        from .settings import load_settings

        cfg = load_settings(home_dir=self.home_dir, cli_overrides=self._cli_overrides, environ=self._environ)
        self.log_level = cfg.log_level
        self.log_level_source = cfg.log_level_source
        self.level_number = _LEVEL_NUMBERS.get(cfg.log_level, logging.INFO)
        self.log_to_file = cfg.log_to_file
        self.log_to_stderr = cfg.log_to_stderr
        self.log_format = cfg.log_format
        self.log_max_bytes = cfg.log_max_bytes
        self.log_backup_count = cfg.log_backup_count
        self.slow_request_ms = cfg.slow_request_ms
        self.slow_request_ms_source = cfg.slow_request_ms_source
        self.trace_max_bytes = cfg.trace_max_bytes
        self.trace_backup_count = cfg.trace_backup_count
        self.telemetry_enabled = cfg.telemetry_enabled
        self.telemetry_source = cfg.telemetry_source
        self.telemetry_max_bytes = cfg.telemetry_max_bytes
        self.telemetry_backup_count = cfg.telemetry_backup_count

    def reload_from_settings(self) -> Dict[str, Any]:
        """Hot-apply updated settings.json values while preserving active CLI/env overrides."""
        with self._lock:
            self._load_effective_config_locked()
            self._server_writer.configure(
                enabled=self.log_to_file,
                max_bytes=self.log_max_bytes,
                backup_count=self.log_backup_count,
            )
            self._trace_writer.configure(
                enabled=self.log_to_file,
                max_bytes=self.trace_max_bytes,
                backup_count=self.trace_backup_count,
            )
            self._telemetry_writer.configure(
                enabled=self.log_to_file,
                max_bytes=self.telemetry_max_bytes,
                backup_count=self.telemetry_backup_count,
            )
            return self._config_summary_locked()

    def _attach_log_handler(self) -> None:
        _GLOBAL_LOG_BRIDGE.register(self)
        self._bridge_attached = True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            was_attached = self._bridge_attached
            self._bridge_attached = False
        if was_attached:
            _GLOBAL_LOG_BRIDGE.unregister(self)
        self._server_writer.close()
        self._trace_writer.close()
        self._telemetry_writer.close()

    def _config_summary_locked(self) -> Dict[str, Any]:
        return {
            "logLevel": self.log_level,
            "logLevelSource": self.log_level_source,
            "logToFile": False if self.mock_only else self.log_to_file,
            "logToStderr": self.log_to_stderr,
            "slowRequestMs": self.slow_request_ms,
            "slowRequestMsSource": self.slow_request_ms_source,
            "telemetryEnabled": False if self.mock_only else self.telemetry_enabled,
            "telemetrySource": self.telemetry_source,
            "logsDisplayDir": self._logs_display_dir,
        }

    def config_summary(self) -> Dict[str, Any]:
        with self._lock:
            return self._config_summary_locked()

    def _write_stderr(self, record: Mapping[str, Any], text_line: str) -> None:
        if not self.log_to_stderr:
            return
        out = (json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n") if self.log_format == "json" else (text_line + "\n")
        with self._stderr_lock:
            try:
                sys.stderr.write(out)
                sys.stderr.flush()
            except OSError:
                self._server_writer.write_errors += 1

    def emit_bridged_log_record(self, record: logging.LogRecord) -> None:
        if self.mock_only or self._closed:
            return
        ctx = get_current_trace_context()
        if ctx is not None and ctx.suppress_disk_write:
            return
        level_name = record.levelname.upper()
        if level_name not in _LEVEL_NUMBERS:
            level_name = "ERROR" if record.levelno >= logging.ERROR else ("WARNING" if record.levelno >= logging.WARNING else ("INFO" if record.levelno >= logging.INFO else "DEBUG"))
        if _LEVEL_NUMBERS[level_name] < self.level_number:
            return
        try:
            raw_msg = record.getMessage()
        except Exception as exc:
            raw_msg = f"<log_format_error:{type(exc).__name__}>"
        msg = sanitize_observability_text(raw_msg, home_dir=self.home_dir, max_len=1024)
        safe_logger = sanitize_observability_text(record.name or "lens_data", home_dir=self.home_dir, max_len=64) or "lens_data"
        ts_iso, ts_ms = _utc_iso_ms(int(round(record.created * 1000)))
        entry: Dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "ts": ts_iso,
            "tsMs": ts_ms,
            "level": level_name,
            "logger": safe_logger,
            "event": "log",
            "message": msg,
            "pid": os.getpid(),
        }
        if ctx is not None:
            entry["requestId"] = ctx.request_id
            entry["traceId"] = ctx.trace_id
            entry["spanId"] = ctx.span_id
            if ctx.parent_span_id:
                entry["parentSpanId"] = ctx.parent_span_id
        if record.exc_info and record.exc_info[0] is not None:
            entry["exceptionType"] = sanitize_observability_text(record.exc_info[0].__name__, home_dir=self.home_dir, max_len=64)

        self._server_writer.write_line(_encode_capped_jsonl_line(entry))
        req_tag = entry.get("requestId", "-")
        self._write_stderr(entry, f"{ts_iso} {level_name} [{req_tag}] {msg}")

    def record_request(
        self,
        ctx: RequestTraceContext,
        *,
        status: int,
        duration_ms: float,
        bytes_out: int,
        resp_body: bytes = b"",
        suppress_disk_logs: bool = False,
        exception_type: Optional[str] = None,
    ) -> None:
        """Record request latency metrics, structured access log, and slow/error trace."""
        eff_suppress = bool(suppress_disk_logs) or bool(ctx.suppress_disk_write)
        st = int(status)
        dur = round(max(0.0, float(duration_ms)), 1)
        slow = dur >= float(self.slow_request_ms)
        error_code = _extract_error_code(resp_body, st)
        is_summary_self = ctx.route == "/api/observability/summary" and st < 400 and not slow

        # Update bounded in-memory metrics (skip self-polling summary 200s and mock mode)
        if not self.mock_only and ctx.route.startswith("/api/") and not is_summary_self:
            with self._lock:
                self._overall_metrics.record(st, dur, slow)
                grp_bucket = self._group_metrics.get(ctx.route_group) or self._group_metrics["service"]
                grp_bucket.record(st, dur, slow)
                route_key = ctx.route if (ctx.route in self._route_metrics or len(self._route_metrics) < MAX_ROUTE_TEMPLATES) else "OTHER"
                r_bucket = self._route_metrics.get(route_key)
                if r_bucket is None:
                    r_bucket = _RouteMetricsBucket(route_key, ctx.route_group)
                    self._route_metrics[route_key] = r_bucket
                r_bucket.record(st, dur, slow)

        # Record slow/error trace (skip in mock mode or when disk-log suppression is active)
        if not self.mock_only and not eff_suppress and (st >= 400 or slow):
            ts_iso, ts_ms = _utc_iso_ms()
            reason = "slow_error" if (st >= 400 and slow) else ("error" if st >= 400 else "slow")
            trace_rec: Dict[str, Any] = {
                "schemaVersion": SCHEMA_VERSION,
                "ts": ts_iso,
                "tsMs": ts_ms,
                "requestId": ctx.request_id,
                "traceId": ctx.trace_id,
                "spanId": ctx.span_id,
                "parentSpanId": ctx.parent_span_id,
                "method": ctx.method,
                "route": ctx.route,
                "routeGroup": ctx.route_group,
                "status": st,
                "durationMs": dur,
                "reason": reason,
                "errorCode": error_code,
                "spans": list(ctx.spans[:MAX_SPANS_PER_REQUEST]),
            }
            with self._lock:
                self._recent_traces.append(trace_rec)
            self._trace_writer.write_line(_encode_capped_jsonl_line(trace_rec))

        # Structured HTTP access log
        if self.mock_only or eff_suppress:
            return
        if st >= 500:
            level_name = "ERROR"
        elif st >= 400 or slow:
            level_name = "WARNING"
        elif ctx.route in _DEBUG_POLLING_ROUTES and st in (200, 204, 304):
            level_name = "DEBUG"
        else:
            level_name = "INFO"

        if _LEVEL_NUMBERS[level_name] < self.level_number:
            return

        ts_iso, ts_ms = _utc_iso_ms()
        msg = f"{ctx.method} {ctx.route} {st} {dur:.1f}ms"
        entry: Dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "ts": ts_iso,
            "tsMs": ts_ms,
            "level": level_name,
            "logger": "lens_data.http",
            "event": "http.request",
            "message": msg,
            "pid": os.getpid(),
            "requestId": ctx.request_id,
            "traceId": ctx.trace_id,
            "spanId": ctx.span_id,
            "method": ctx.method,
            "route": ctx.route,
            "routeGroup": ctx.route_group,
            "status": st,
            "durationMs": dur,
            "bytesOut": max(0, int(bytes_out)),
            "slow": slow,
        }
        if ctx.parent_span_id:
            entry["parentSpanId"] = ctx.parent_span_id
        if error_code:
            entry["errorCode"] = error_code
        if exception_type:
            entry["exceptionType"] = sanitize_observability_text(exception_type, home_dir=self.home_dir, max_len=64)

        self._server_writer.write_line(_encode_capped_jsonl_line(entry))
        self._write_stderr(entry, f"{ts_iso} {level_name} [{ctx.request_id}] {msg}")

    def _validate_and_sanitize_event(
        self,
        raw_ev: Any,
        *,
        client_session_id: str,
        locale: str,
        theme: str,
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(raw_ev, Mapping):
            return None
        ev_name = raw_ev.get("event")
        if not isinstance(ev_name, str) or ev_name not in _ALLOWED_TELEMETRY_EVENTS:
            return None
        raw_ts = raw_ev.get("tsMs")
        if raw_ts is None:
            ts_iso, ts_ms = _utc_iso_ms()
        elif isinstance(raw_ts, int) and not isinstance(raw_ts, bool) and 1_000_000_000_000 <= raw_ts <= 9_999_999_999_999:
            ts_iso, ts_ms = _utc_iso_ms(raw_ts)
        else:
            ts_iso, ts_ms = _utc_iso_ms()

        route = normalize_ui_route(raw_ev.get("route"))
        raw_req_id = raw_ev.get("requestId")
        req_id = raw_req_id.strip() if isinstance(raw_req_id, str) and _is_safe_identifier(raw_req_id.strip(), _REQUEST_ID_RE) else None
        raw_trace_id = raw_ev.get("traceId")
        trace_id = raw_trace_id.strip().lower() if isinstance(raw_trace_id, str) and _TRACE_ID_RE.fullmatch(raw_trace_id.strip().lower()) else None

        raw_props = raw_ev.get("props")
        if raw_props is None:
            raw_props = {}
        if not isinstance(raw_props, Mapping):
            return None
        # Reject nested objects/arrays inside props
        for pv in raw_props.values():
            if isinstance(pv, (dict, list)):
                return None

        clean_props = self._sanitize_event_props(ev_name, raw_props)
        if clean_props is None:
            return None

        record: Dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "ts": ts_iso,
            "tsMs": ts_ms,
            "clientSessionId": client_session_id,
            "locale": locale,
            "theme": theme,
            "event": ev_name,
            "route": route,
            "props": clean_props,
        }
        if req_id:
            record["requestId"] = req_id
        if trace_id:
            record["traceId"] = trace_id
        return record

    def _safe_nonneg_num(self, val: Any, *, max_val: float = 3_600_000.0, decimals: int = 1) -> Optional[float]:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        try:
            fval = float(val)
        except (OverflowError, ValueError, TypeError):
            return None
        if not math.isfinite(fval) or fval < 0.0 or fval > max_val:
            return None
        return round(fval, decimals)

    def _sanitize_event_props(self, ev_name: str, raw_props: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        # Never duplicate route or requestId inside props (B9)
        props: Dict[str, Any] = {}
        if ev_name == "ui.app_boot":
            loc = raw_props.get("locale")
            if isinstance(loc, str) and loc in _ALLOWED_LOCALES:
                props["locale"] = loc
            thm = raw_props.get("theme")
            if isinstance(thm, str) and thm in _ALLOWED_THEMES:
                props["theme"] = thm
            bms = self._safe_nonneg_num(raw_props.get("bootMs"))
            if bms is not None:
                props["bootMs"] = bms
            vb = raw_props.get("viewportBucket")
            if isinstance(vb, str) and _is_safe_identifier(vb.strip().lower(), _VIEWPORT_RE):
                props["viewportBucket"] = vb.strip().lower()
            return props

        if ev_name == "ui.route_view":
            fr = raw_props.get("fromRoute")
            if isinstance(fr, str) and fr.strip():
                props["fromRoute"] = normalize_ui_route(fr)
            om = raw_props.get("overviewMode")
            if isinstance(om, str) and _is_safe_identifier(om.strip().lower(), _OVERVIEW_MODE_RE):
                props["overviewMode"] = om.strip().lower()
            dms = self._safe_nonneg_num(raw_props.get("durationMs"))
            if dms is not None:
                props["durationMs"] = dms
            return props

        if ev_name == "ui.action":
            act = raw_props.get("action")
            if not isinstance(act, str) or act.strip() not in _ALLOWED_UI_ACTIONS:
                return None
            props["action"] = act.strip()
            tgt = raw_props.get("target")
            if isinstance(tgt, str) and tgt.strip():
                t_clean = tgt.strip().lower()
                if _is_safe_identifier(t_clean, _SHORT_TOKEN_RE):
                    props["target"] = t_clean
            return props

        if ev_name == "ui.web_vital":
            metric = raw_props.get("metric")
            if not isinstance(metric, str) or metric.strip().upper() not in _ALLOWED_WEB_VITALS:
                return None
            m_canon = metric.strip().upper()
            dec = 4 if m_canon == "CLS" else 1
            val = self._safe_nonneg_num(raw_props.get("value"), max_val=600_000.0, decimals=dec)
            if val is None:
                return None
            rating = raw_props.get("rating")
            if not isinstance(rating, str) or rating.strip() not in _ALLOWED_VITAL_RATINGS:
                return None
            props["metric"] = m_canon
            props["value"] = val
            props["rating"] = rating.strip()
            return props

        if ev_name == "ui.error":
            err_name = raw_props.get("errorName")
            if not isinstance(err_name, str) or not _is_safe_identifier(err_name.strip(), _ERROR_NAME_RE):
                return None
            src = raw_props.get("source")
            if not isinstance(src, str) or src.strip() not in _ALLOWED_ERROR_SOURCES:
                return None
            raw_msg = raw_props.get("message")
            msg = sanitize_observability_text(raw_msg if isinstance(raw_msg, str) else "", home_dir=self.home_dir, max_len=120)
            props["errorName"] = err_name.strip()
            props["message"] = msg
            props["source"] = src.strip()
            comp = raw_props.get("component")
            if isinstance(comp, str) and comp.strip() and _is_safe_identifier(comp.strip(), _ERROR_NAME_RE):
                props["component"] = comp.strip()
            return props

        if ev_name == "ui.api_error":
            ep = raw_props.get("endpoint")
            if not isinstance(ep, str) or not ep.strip():
                return None
            props["endpoint"] = normalize_api_route(ep)
            st_val = raw_props.get("status")
            if isinstance(st_val, int) and not isinstance(st_val, bool) and 0 <= st_val <= 599:
                props["status"] = st_val
            else:
                return None
            code = raw_props.get("code")
            if isinstance(code, str) and _is_safe_identifier(code.strip(), _ERROR_CODE_RE):
                props["code"] = code.strip()
            dms = self._safe_nonneg_num(raw_props.get("durationMs"))
            if dms is not None:
                props["durationMs"] = dms
            return props

        if ev_name == "ui.slow_interaction":
            inter = raw_props.get("interaction")
            if not isinstance(inter, str) or not _is_safe_identifier(inter.strip().lower(), _SHORT_TOKEN_RE):
                return None
            dms = self._safe_nonneg_num(raw_props.get("durationMs"))
            if dms is None:
                return None
            props["interaction"] = inter.strip().lower()
            props["durationMs"] = dms
            return props

        return None

    def ingest_telemetry_events(self, payload: Mapping[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """Validate and ingest local-only product telemetry batch (strict allowlist + rate limit)."""
        sv = payload.get("schemaVersion")
        if sv != SCHEMA_VERSION or isinstance(sv, bool):
            return 400, {"ok": False, "error": "invalid_observability_event", "message": "schemaVersion must be 1."}
        raw_events = payload.get("events")
        if not isinstance(raw_events, list) or len(raw_events) > MAX_TELEMETRY_BATCH_EVENTS:
            return 400, {
                "ok": False,
                "error": "invalid_observability_event",
                "message": f"events must be a list of at most {MAX_TELEMETRY_BATCH_EVENTS} items.",
            }

        raw_csid = payload.get("clientSessionId")
        if raw_csid is None:
            csid = "cs_anonymous"
        elif isinstance(raw_csid, str) and _is_safe_identifier(raw_csid.strip(), _CLIENT_SESSION_RE):
            csid = raw_csid.strip()
        else:
            return 400, {"ok": False, "error": "invalid_observability_event", "message": "Invalid clientSessionId."}

        raw_locale = payload.get("locale")
        locale = raw_locale if isinstance(raw_locale, str) and raw_locale in _ALLOWED_LOCALES else "en"
        raw_theme = payload.get("theme")
        theme = raw_theme if isinstance(raw_theme, str) and raw_theme in _ALLOWED_THEMES else "paper"

        if self.mock_only:
            return 200, {
                "ok": True,
                "mockOnly": True,
                "accepted": 0,
                "dropped": len(raw_events),
                "rateLimited": False,
                "telemetryEnabled": False,
            }

        active_ctx = get_current_trace_context()
        if (active_ctx is not None and active_ctx.suppress_disk_write) or not self.telemetry_enabled:
            return 200, {
                "ok": True,
                "accepted": 0,
                "dropped": len(raw_events),
                "rateLimited": False,
                "telemetryEnabled": False,
            }

        accepted = 0
        dropped = 0
        rate_limited = False
        records_to_write: List[bytes] = []
        now_mono = time.monotonic()

        with self._lock:
            cutoff = now_mono - TELEMETRY_RATE_WINDOW_SEC
            while self._telemetry_rate_window and self._telemetry_rate_window[0] < cutoff:
                self._telemetry_rate_window.popleft()

            for raw_ev in raw_events:
                if len(self._telemetry_rate_window) >= TELEMETRY_RATE_LIMIT_PER_MIN:
                    dropped += 1
                    rate_limited = True
                    self._telemetry_dropped_total += 1
                    self._telemetry_rate_limited_total += 1
                    continue
                rec = self._validate_and_sanitize_event(
                    raw_ev,
                    client_session_id=csid,
                    locale=locale,
                    theme=theme,
                )
                if rec is None:
                    dropped += 1
                    self._telemetry_dropped_total += 1
                    continue
                # Encode strictly BEFORE mutating in-memory counters so encoding errors never leave partial state
                try:
                    encoded_line = _encode_capped_jsonl_line(rec)
                except (TypeError, ValueError, UnicodeEncodeError):
                    dropped += 1
                    self._telemetry_dropped_total += 1
                    continue
                self._telemetry_rate_window.append(now_mono)
                accepted += 1
                self._telemetry_accepted_total += 1
                ev_name = rec["event"]
                self._telemetry_by_event[ev_name] = self._telemetry_by_event.get(ev_name, 0) + 1

                if ev_name == "ui.error":
                    self._telemetry_error_total += 1
                    ep = rec["props"]
                    self._telemetry_recent_errors.append({
                        "tsMs": rec["tsMs"],
                        "route": rec["route"],
                        "errorName": ep["errorName"],
                        "message": ep["message"],
                        "source": ep["source"],
                        "component": ep.get("component"),
                    })
                elif ev_name == "ui.web_vital":
                    vp = rec["props"]
                    m_key = vp["metric"]
                    bucket = self._telemetry_web_vitals.get(m_key)
                    if bucket is None:
                        bucket = _WebVitalBucket(m_key)
                        self._telemetry_web_vitals[m_key] = bucket
                    bucket.record(vp["value"], vp["rating"])

                records_to_write.append(encoded_line)

        for line in records_to_write:
            self._telemetry_writer.write_line(line)

        return 200, {
            "ok": True,
            "accepted": accepted,
            "dropped": dropped,
            "rateLimited": rate_limited,
            "telemetryEnabled": True,
        }

    def update_settings(
        self,
        payload: Mapping[str, Any],
        *,
        backup_root: Optional[pathlib.Path] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """Validate and safely persist observability settings via backup + atomic replace."""
        if self.mock_only:
            return 403, {
                "ok": False,
                "error": "mock_only_read_only",
                "message": "Server is running in read-only --mock-only mode.",
            }
        from .errors import LensApiError
        from .settings import normalize_log_level, update_observability_settings

        allowed_fields = frozenset({"telemetryEnabled", "logLevel", "slowRequestMs"})
        unknown = [k for k in payload.keys() if k not in allowed_fields]
        if unknown or not payload:
            return 400, {
                "ok": False,
                "error": "invalid_observability_setting",
                "message": "Provide at least one valid field from telemetryEnabled, logLevel, slowRequestMs.",
            }

        updates: Dict[str, Any] = {}
        if "telemetryEnabled" in payload:
            val = payload["telemetryEnabled"]
            if not isinstance(val, bool):
                return 400, {"ok": False, "error": "invalid_observability_setting", "message": "telemetryEnabled must be a boolean."}
            updates["telemetryEnabled"] = val

        if "logLevel" in payload:
            lvl = normalize_log_level(payload["logLevel"])
            if lvl is None:
                return 400, {"ok": False, "error": "invalid_observability_setting", "message": "logLevel must be DEBUG, INFO, WARNING, or ERROR."}
            updates["logLevel"] = lvl

        if "slowRequestMs" in payload:
            raw_ms = payload["slowRequestMs"]
            if isinstance(raw_ms, bool) or not isinstance(raw_ms, int) or not (10 <= raw_ms <= 60000):
                return 400, {"ok": False, "error": "invalid_observability_setting", "message": "slowRequestMs must be an integer between 10 and 60000."}
            updates["slowRequestMs"] = raw_ms

        try:
            backup_path, applied_cfg = update_observability_settings(
                updates,
                home_dir=self.home_dir,
                backup_root=backup_root,
                on_applied=self.reload_from_settings,
            )
        except LensApiError as exc:
            return exc.status_code, {"ok": False, "error": exc.code, "message": exc.message}

        cfg_out = applied_cfg if isinstance(applied_cfg, dict) else self.config_summary()
        source_map = {
            "logLevel": cfg_out.get("logLevelSource"),
            "telemetryEnabled": cfg_out.get("telemetrySource"),
            "slowRequestMs": cfg_out.get("slowRequestMsSource"),
        }
        overridden = [f for f in ("logLevel", "telemetryEnabled", "slowRequestMs") if f in updates and source_map.get(f) in ("cli", "env")]
        return 200, {
            "ok": True,
            "config": cfg_out,
            "backupPath": backup_path,
            "overriddenFields": overridden,
        }

    def build_config_handshake(self) -> Dict[str, Any]:
        cfg = self.config_summary()
        return {
            "ok": True,
            "schemaVersion": SCHEMA_VERSION,
            "mockOnly": self.mock_only,
            "telemetryEnabled": cfg["telemetryEnabled"],
            "telemetrySource": cfg["telemetrySource"],
            "logLevel": cfg["logLevel"],
            "logLevelSource": cfg["logLevelSource"],
            "slowRequestMs": cfg["slowRequestMs"],
            "slowRequestMsSource": cfg["slowRequestMsSource"],
        }

    def build_summary(self, *, port: int = 0) -> Dict[str, Any]:
        _, sampled_at = _utc_iso_ms()
        uptime_sec = max(0, int(time.monotonic() - self.started_mono))
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}"

        if self.mock_only:
            empty_bucket = _GroupMetricsBucket(maxlen=1).to_dict()
            return {
                "ok": True,
                "schemaVersion": SCHEMA_VERSION,
                "available": False,
                "mockOnly": True,
                "sampledAt": sampled_at,
                "service": {
                    "pid": os.getpid(),
                    "port": int(port),
                    "python": py_ver,
                    "uptimeSec": uptime_sec,
                },
                "config": self.config_summary(),
                "storage": {
                    "serverLogBytes": 0,
                    "tracesLogBytes": 0,
                    "telemetryLogBytes": 0,
                    "totalBytes": 0,
                    "includesRotated": True,
                },
                "metrics": {
                    "overall": dict(empty_bucket),
                    "byGroup": {g: dict(empty_bucket) for g in API_GROUPS},
                    "topSlowRoutes": [],
                },
                "recentTraces": [],
                "telemetry": {
                    "enabled": False,
                    "acceptedTotal": 0,
                    "droppedTotal": 0,
                    "rateLimitedTotal": 0,
                    "byEvent": {},
                    "errorTotal": 0,
                    "recentErrors": [],
                    "webVitals": {},
                },
            }

        server_b = self._server_writer.storage_bytes()
        traces_b = self._trace_writer.storage_bytes()
        tel_b = self._telemetry_writer.storage_bytes()

        with self._lock:
            cfg = self._config_summary_locked()
            overall = self._overall_metrics.to_dict()
            by_group = {g: self._group_metrics[g].to_dict() for g in API_GROUPS}
            route_rows = [b.to_dict() for b in self._route_metrics.values()]
            route_rows.sort(
                key=lambda r: (
                    r["p95Ms"] if r["p95Ms"] is not None else -1.0,
                    r["maxMs"] if r["maxMs"] is not None else -1.0,
                    r["requests"],
                ),
                reverse=True,
            )
            top_slow = route_rows[:10]
            recent_traces = list(reversed(self._recent_traces))[:SUMMARY_RECENT_TRACES]
            telemetry = {
                "enabled": cfg["telemetryEnabled"],
                "acceptedTotal": self._telemetry_accepted_total,
                "droppedTotal": self._telemetry_dropped_total,
                "rateLimitedTotal": self._telemetry_rate_limited_total,
                "byEvent": dict(self._telemetry_by_event),
                "errorTotal": self._telemetry_error_total,
                "recentErrors": list(reversed(self._telemetry_recent_errors)),
                "webVitals": {k: v.to_dict() for k, v in self._telemetry_web_vitals.items()},
            }

        return {
            "ok": True,
            "schemaVersion": SCHEMA_VERSION,
            "available": True,
            "mockOnly": False,
            "sampledAt": sampled_at,
            "service": {
                "pid": os.getpid(),
                "port": int(port),
                "python": py_ver,
                "uptimeSec": uptime_sec,
            },
            "config": cfg,
            "storage": {
                "serverLogBytes": server_b,
                "tracesLogBytes": traces_b,
                "telemetryLogBytes": tel_b,
                "totalBytes": server_b + traces_b + tel_b,
                "includesRotated": True,
            },
            "metrics": {
                "overall": overall,
                "byGroup": by_group,
                "topSlowRoutes": top_slow,
            },
            "recentTraces": recent_traces,
            "telemetry": telemetry,
        }

    def _rescrub_value(self, val: Any, *, max_len: int = 1024) -> Any:
        if isinstance(val, str):
            return sanitize_observability_text(val, home_dir=self.home_dir, max_len=max_len)
        if isinstance(val, list):
            return [self._rescrub_value(it, max_len=max_len) for it in val]
        if isinstance(val, dict):
            return {str(k): self._rescrub_value(v, max_len=max_len) for k, v in val.items()}
        return val

    def _sanitize_export_log_record(self, rec: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(rec, Mapping):
            return None
        level = rec.get("level")
        event = rec.get("event")
        message = rec.get("message")
        ts = rec.get("ts")
        if (
            not isinstance(level, str) or level not in _LEVEL_NUMBERS
            or not isinstance(event, str) or not isinstance(message, str)
            or not isinstance(ts, str)
        ):
            return None
        int_keys = ("schemaVersion", "tsMs", "pid", "status", "bytesOut")
        str_keys = (
            "ts", "level", "logger", "event", "message", "requestId", "traceId",
            "spanId", "parentSpanId", "method", "route", "routeGroup", "errorCode", "exceptionType",
        )
        out: Dict[str, Any] = {}
        for k, v in rec.items():
            if k not in _ALLOWED_LOG_RECORD_KEYS or isinstance(v, (dict, list)):
                continue
            if k in int_keys:
                if isinstance(v, int) and not isinstance(v, bool):
                    out[k] = v
            elif k == "durationMs":
                num = self._safe_nonneg_num(v, max_val=86_400_000.0, decimals=1)
                if num is not None:
                    out[k] = num
            elif k == "slow":
                if isinstance(v, bool):
                    out[k] = v
            elif k in str_keys and isinstance(v, str):
                if k == "requestId" and not _is_safe_identifier(v.strip(), _REQUEST_ID_RE):
                    continue
                if k == "errorCode" and not _is_safe_identifier(v.strip(), _ERROR_CODE_RE):
                    continue
                max_l = 1024 if k == "message" else 128
                out[k] = sanitize_observability_text(v, home_dir=self.home_dir, max_len=max_l)
        if "message" not in out or "level" not in out or "event" not in out or "ts" not in out:
            return None
        out.setdefault("schemaVersion", SCHEMA_VERSION)
        return out

    def _sanitize_export_trace_record(self, rec: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(rec, Mapping):
            return None
        req_id = rec.get("requestId")
        route = rec.get("route")
        ts = rec.get("ts")
        if not isinstance(req_id, str) or not isinstance(route, str) or not isinstance(ts, str):
            return None
        int_keys = ("schemaVersion", "tsMs", "status")
        str_keys = ("ts", "requestId", "traceId", "spanId", "method", "route", "routeGroup", "reason")
        nullable_str_keys = ("parentSpanId", "errorCode")
        out: Dict[str, Any] = {}
        for k, v in rec.items():
            if k not in _ALLOWED_TRACE_RECORD_KEYS:
                continue
            if k == "spans":
                if not isinstance(v, list):
                    continue
                clean_spans: List[Dict[str, Any]] = []
                for sp in v[:MAX_SPANS_PER_REQUEST]:
                    if not isinstance(sp, Mapping):
                        continue
                    sp_id = sp.get("spanId")
                    sp_name = sp.get("name")
                    sp_status = sp.get("status")
                    sp_off = self._safe_nonneg_num(sp.get("offsetMs"), max_val=86_400_000.0, decimals=1)
                    sp_dur = self._safe_nonneg_num(sp.get("durationMs"), max_val=86_400_000.0, decimals=1)
                    if (
                        not isinstance(sp_id, str) or not isinstance(sp_name, str)
                        or sp_status not in ("ok", "error")
                        or sp_off is None or sp_dur is None
                    ):
                        continue
                    p_id = sp.get("parentSpanId")
                    clean_spans.append({
                        "spanId": sanitize_observability_text(sp_id, home_dir=self.home_dir, max_len=32),
                        "parentSpanId": sanitize_observability_text(p_id, home_dir=self.home_dir, max_len=32) if isinstance(p_id, str) else None,
                        "name": _sanitize_span_name(sp_name),
                        "offsetMs": sp_off,
                        "durationMs": sp_dur,
                        "status": sp_status,
                    })
                out["spans"] = clean_spans
            elif isinstance(v, (dict, list)):
                continue
            elif k in int_keys:
                if isinstance(v, int) and not isinstance(v, bool):
                    out[k] = v
            elif k == "durationMs":
                num = self._safe_nonneg_num(v, max_val=86_400_000.0, decimals=1)
                if num is not None:
                    out[k] = num
            elif k in str_keys and isinstance(v, str):
                if k == "requestId":
                    out[k] = v.strip() if _is_safe_identifier(v.strip(), _REQUEST_ID_RE) else "req_redacted"
                elif k == "route":
                    out[k] = normalize_api_route(v)
                else:
                    out[k] = sanitize_observability_text(v, home_dir=self.home_dir, max_len=128)
            elif k in nullable_str_keys:
                if v is None:
                    out[k] = None
                elif isinstance(v, str):
                    if k == "errorCode" and not _is_safe_identifier(v.strip(), _ERROR_CODE_RE):
                        out[k] = None
                    else:
                        out[k] = sanitize_observability_text(v, home_dir=self.home_dir, max_len=128)
        if "requestId" not in out or "route" not in out or "ts" not in out:
            return None
        out.setdefault("schemaVersion", SCHEMA_VERSION)
        out.setdefault("spans", [])
        return out

    def _sanitize_export_telemetry_record(self, rec: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(rec, Mapping):
            return None
        raw_csid = rec.get("clientSessionId")
        csid = raw_csid.strip() if isinstance(raw_csid, str) and _is_safe_identifier(raw_csid.strip(), _CLIENT_SESSION_RE) else "cs_anonymous"
        raw_loc = rec.get("locale")
        locale = raw_loc if isinstance(raw_loc, str) and raw_loc in _ALLOWED_LOCALES else "en"
        raw_thm = rec.get("theme")
        theme = raw_thm if isinstance(raw_thm, str) and raw_thm in _ALLOWED_THEMES else "paper"
        return self._validate_and_sanitize_event(
            rec,
            client_session_id=csid,
            locale=locale,
            theme=theme,
        )

    def build_export_bundle(
        self,
        *,
        port: int = 0,
        log_lines: int = 200,
        trace_limit: int = 50,
        telemetry_limit: int = 200,
        max_bytes: int = MAX_EXPORT_BYTES,
    ) -> Tuple[str, bytes]:
        """Build sanitized diagnostic export bundle guaranteed <= 2 MiB UTF-8 valid JSON."""
        eff_log_lines = max(1, min(500, int(log_lines)))
        eff_trace_limit = max(1, min(100, int(trace_limit)))
        eff_tel_limit = max(1, min(500, int(telemetry_limit)))
        exported_at, _ = _utc_iso_ms()
        stamp = dt.datetime.now(tz=dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        filename = f"backread-diagnostics-{stamp}.json"

        safe_platform = sanitize_observability_text(
            f"{platform.system()}-{platform.machine()}",
            home_dir=self.home_dir,
            max_len=64,
        )
        safe_python = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"[:32]
        uptime_sec = max(0, min(2**63 - 1, int(time.monotonic() - self.started_mono)))
        safe_pid = max(0, min(2**63 - 1, int(os.getpid())))
        safe_port = max(0, min(2**63 - 1, int(port)))

        summary = self._rescrub_value(self.build_summary(port=safe_port), max_len=512)
        trunc_logs = False
        trunc_traces = False
        trunc_tel = False

        if self.mock_only:
            recent_logs: List[Dict[str, Any]] = []
            recent_traces: List[Dict[str, Any]] = []
            recent_telemetry: List[Dict[str, Any]] = []
        else:
            raw_logs, trunc_logs = self._server_writer.read_tail_records(eff_log_lines)
            raw_traces, trunc_traces = self._trace_writer.read_tail_records(eff_trace_limit)
            raw_tel, trunc_tel = self._telemetry_writer.read_tail_records(eff_tel_limit)
            if not raw_traces and not self.log_to_file:
                with self._lock:
                    raw_traces = list(reversed(self._recent_traces))[:eff_trace_limit]
            recent_logs = [c for r in raw_logs if (c := self._sanitize_export_log_record(r)) is not None]
            recent_traces = [c for r in raw_traces if (c := self._sanitize_export_trace_record(r)) is not None]
            recent_telemetry = [c for r in raw_tel if (c := self._sanitize_export_telemetry_record(r)) is not None]

        truncated: Dict[str, bool] = {
            "logs": trunc_logs,
            "traces": trunc_traces,
            "telemetry": trunc_tel,
        }
        bundle: Dict[str, Any] = {
            "ok": True,
            "bundleType": "backread-diagnostics",
            "schemaVersion": SCHEMA_VERSION,
            "exportedAt": exported_at,
            "mockOnly": self.mock_only,
            "redactionApplied": True,
            "truncated": truncated,
            "environment": {
                "platform": safe_platform,
                "python": safe_python,
                "pid": safe_pid,
                "port": safe_port,
                "uptimeSec": uptime_sec,
            },
            "summary": summary,
            "recentLogs": recent_logs,
            "recentTraces": recent_traces,
            "recentTelemetry": recent_telemetry,
        }

        def _encode(doc: Mapping[str, Any]) -> bytes:
            return json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")

        encoded = _encode(bundle)
        if len(encoded) <= max_bytes:
            return filename, encoded

        # Deterministic 5-stage truncation priority (#13 B11): oldest items live at list tail (newest-first)
        def _shrink_list(target: List[Any], flag_key: str) -> bytes:
            nonlocal encoded
            while target and len(encoded) > max_bytes:
                drop_n = max(1, len(target) // 2) if len(encoded) > max_bytes + 65536 else 1
                del target[-drop_n:]
                truncated[flag_key] = True
                encoded = _encode(bundle)
            return encoded

        _shrink_list(recent_telemetry, "telemetry")
        _shrink_list(recent_logs, "logs")
        _shrink_list(recent_traces, "traces")
        if isinstance(summary, dict) and isinstance(summary.get("recentTraces"), list):
            _shrink_list(summary["recentTraces"], "traces")
        if isinstance(summary, dict) and isinstance(summary.get("telemetry"), dict) and isinstance(summary["telemetry"].get("recentErrors"), list):
            _shrink_list(summary["telemetry"]["recentErrors"], "telemetry")

        if len(encoded) <= max_bytes:
            return filename, encoded

        # Amendment C minimal fallback guaranteed <= 2_097_152 UTF-8 bytes
        fallback = {
            "ok": True,
            "bundleType": "backread-diagnostics",
            "schemaVersion": SCHEMA_VERSION,
            "exportedAt": exported_at[:32],
            "mockOnly": self.mock_only,
            "redactionApplied": True,
            "truncated": {"logs": True, "traces": True, "telemetry": True, "summary": True},
            "environment": {
                "platform": safe_platform.encode("ascii", errors="ignore").decode("ascii")[:64],
                "python": safe_python.encode("ascii", errors="ignore").decode("ascii")[:32],
                "pid": safe_pid,
                "port": safe_port,
                "uptimeSec": uptime_sec,
            },
            "summary": None,
            "recentLogs": [],
            "recentTraces": [],
            "recentTelemetry": [],
        }
        return filename, _encode(fallback)


def create_observability_runtime(
    *,
    home_dir: pathlib.Path,
    agent_lens_home: Optional[pathlib.Path] = None,
    mock_only: bool = False,
    cli_overrides: Optional[Mapping[str, Any]] = None,
    environ: Optional[Mapping[str, str]] = None,
    attach_logger: bool = True,
) -> ObservabilityRuntime:
    return ObservabilityRuntime(
        home_dir=home_dir,
        agent_lens_home=agent_lens_home,
        mock_only=mock_only,
        cli_overrides=cli_overrides,
        environ=environ,
        attach_logger=attach_logger,
    )
