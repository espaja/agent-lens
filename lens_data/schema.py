"""Shared schema constants, type aliases, and pure stdlib helpers (schemaVersion: 2)."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

SCHEMA_VERSION = 2

# Lightweight JSON-contract aliases (canonical structural interfaces live in web/src/types/lens.ts)
GlobalItem = Dict[str, Any]
MountItem = Dict[str, Any]
WorkspaceNode = Dict[str, Any]
ModifiedFileItem = Dict[str, Any]
SessionAnomaly = Dict[str, Any]
SessionSummary = Dict[str, Any]
AuditFinding = Dict[str, Any]
AwakenedItem = Dict[str, Any]
TurnTriggeredSkill = Dict[str, Any]
SessionTurn = Dict[str, Any]
RosterMember = Dict[str, Any]
BoardPost = Dict[str, Any]
ArtifactRef = Dict[str, Any]
TokenStats = Dict[str, Any]
CardiogramSpike = Dict[str, Any]
CardiogramSlice = Dict[str, Any]
CardiogramLane = Dict[str, Any]
CardiogramData = Dict[str, Any]
EquipmentChip = Dict[str, Any]
DeliverableWafer = Dict[str, Any]
TmpDraftFile = Dict[str, Any]

_ISO_FRAC_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$")
_URL_USERINFO_RE = re.compile(r"\b((?:https?|ftp|ssh|git|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?)://)([^/\s@]+)@", re.IGNORECASE)
_AUTH_SCHEME_HEADER_RE = re.compile(r"(?i)\b(Authorization\s*:\s*)(Bearer|Basic|Token)\s+([^\s'\",;]+)")
_AUTH_BARE_HEADER_RE = re.compile(r"(?i)\b(Authorization\s*:\s*)([^\s'\",;]+)")
_BEARER_STANDALONE_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{8,})")
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}"
    r"|sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}|AKIA[0-9A-Z]{16}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:[A-Z0-9_]*_)?(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|private[_-]?key|secret[_-]?key|token|secret|password|passwd))\b(\s*[:=]\s*)(['\"]?)([^\s'\",;}{]+)\3"
)
_IPV4_RE = re.compile(r"(?<![\d.])((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3})(?![\d.])")


def safe_load_json(path: pathlib.Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def to_file_url(path: pathlib.Path) -> str:
    try:
        if (resolved := path.resolve()).is_absolute():
            return resolved.as_uri()
    except OSError:
        s = str(path)
        return ("file://" + s) if s.startswith("/") else ""
    s = str(path)
    return ("file://" + s) if s.startswith("/") else ""


def uri_to_path(uri: str) -> Optional[pathlib.Path]:
    if not uri or not isinstance(uri, str):
        return None
    raw = uri.strip()
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        if parsed.scheme == "file" and (p := unquote(parsed.path)):
            return pathlib.Path(p)
        return None
    return pathlib.Path(raw) if raw.startswith("/") else None


def display_path(path: pathlib.Path, home_dir: Optional[pathlib.Path] = None) -> str:
    try:
        return f"~/{path.relative_to(home_dir or pathlib.Path.home()).as_posix()}"
    except ValueError:
        return str(path)


def expand_home_path(raw: str, home_dir: pathlib.Path) -> pathlib.Path:
    s = raw.strip()
    return home_dir if s == "~" else (home_dir / s[2:] if s.startswith("~/") else pathlib.Path(s))


def line_count(path: pathlib.Path) -> int:
    try:
        if not path.is_file():
            return 0
        txt = path.read_text(encoding="utf-8", errors="replace")
        return txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
    except OSError:
        return 0


def read_excerpt(path: pathlib.Path, max_lines: int = 16, max_chars: int = 2400) -> str:
    try:
        if not path.is_file():
            return "Local file not found"
        lines: List[str] = []
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if (st := raw.rstrip()):
                    lines.append(st)
                    if len(lines) >= max_lines:
                        break
        out = "\n".join(lines)
        return (out[:max_chars].rstrip() + "...") if len(out) > max_chars else out
    except PermissionError:
        return "Directory read permission required"
    except OSError:
        return "Unable to read file"


def parse_skill_desc(path: pathlib.Path) -> str:
    default_desc = "On-demand workflow and script skill package"
    try:
        if not path.is_file():
            return default_desc
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return default_desc
    search = lines
    if lines and lines[0].strip() == "---":
        if (end := next((i for i in range(1, min(len(lines), 80)) if lines[i].strip() == "---"), None)) is not None:
            search = lines[1:end]
    for idx, ln in enumerate(search):
        if not (m := re.match(r"^description:\s*(.*)$", ln)):
            continue
        val = m.group(1).strip()
        if val in (">-", ">", "|-", "|", ""):
            parts = []
            for sub in search[idx + 1 :]:
                if sub and not sub[0].isspace():
                    break
                if sub.strip():
                    parts.append(sub.strip())
            if (joined := " ".join(parts).strip()):
                return joined[:120]
        elif (cleaned := val.strip("'\"")):
            return cleaned[:120]
    return default_desc


def slugify_id(text: str, fallback: str = "item") -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip().lower()).strip("-") or fallback


def parse_iso_timestamp(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s or s.startswith("0001-01-01"):
        return None
    if (m := _ISO_FRAC_RE.match(s)):
        d, t_part, frac, tz = m.groups()
        iso_s = f"{d}T{t_part}" + (f".{(frac + '000000')[:6]}" if frac else "")
        if tz:
            iso_s += "+00:00" if tz == "Z" else (f"{tz[:3]}:{tz[3:]}" if len(tz) == 5 and ":" not in tz else tz)
    else:
        iso_s = s.replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(iso_s)
        return (parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed).timestamp()
    except ValueError:
        return None


def ts_to_iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts and ts > 0 else ""


def ts_to_local_hhmm(ts: Optional[float]) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone().strftime("%H:%M") if ts and ts > 0 else ""


def fmt_time_ago(ts: float, now_ts: Optional[float] = None) -> str:
    if not ts or ts <= 0:
        return "Unknown"
    delta = max(0.0, (now_ts if now_ts is not None else dt.datetime.now(tz=dt.timezone.utc).timestamp()) - ts)
    if delta < 90:
        return "Just now"
    if delta < 3600:
        return f"{max(1, int(delta // 60))}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def now_scanned_at() -> str:
    return dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def scrub_sensitive_text(text: str) -> str:
    if not text:
        return text
    out = _URL_USERINFO_RE.sub(r"\1<REDACTED_AUTH>@", text)
    out = _AUTH_SCHEME_HEADER_RE.sub(lambda m: m.group(0) if m.group(3).startswith("<REDACTED_") else f"{m.group(1)}{m.group(2)} <REDACTED_SECRET>", out)
    out = _AUTH_BARE_HEADER_RE.sub(lambda m: m.group(0) if m.group(2).lower() in ("bearer", "basic", "token") or m.group(2).startswith("<REDACTED_") else f"{m.group(1)}<REDACTED_SECRET>", out)
    out = _BEARER_STANDALONE_RE.sub(lambda m: m.group(0) if m.group(2).startswith("<REDACTED_") else f"{m.group(1)} <REDACTED_SECRET>", out)
    out = _KNOWN_TOKEN_RE.sub("<REDACTED_SECRET>", out)
    out = _KV_SECRET_RE.sub(lambda m: m.group(0) if m.group(4).startswith("<REDACTED_") else f"{m.group(1)}{m.group(2)}{m.group(3)}<REDACTED_SECRET>{m.group(3)}", out)
    return _IPV4_RE.sub(lambda m: m.group(1) if m.group(1) == "127.0.0.1" else "<REDACTED_IP>", out)
