"""Stdlib local HTTP API & static file server for Backread (default 127.0.0.1:4318)."""

from __future__ import annotations

import json
import math
import os
import pathlib
import socket
import socketserver
import sys
import threading
import time
import zlib
from typing import TYPE_CHECKING, Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from .errors import LensApiError
from .observability import (
    ObservabilityRuntime,
    begin_request_context,
    create_observability_runtime,
    end_request_context,
    format_server_timing,
    get_current_trace_context,
    normalize_api_route,
    parse_or_create_request_id,
    parse_or_create_traceparent,
    sanitize_observability_text,
    trace_span,
)

if TYPE_CHECKING:
    from .session_store import SessionStore
    from .skill_manager import SkillManager


class HTTPStatus:
    OK = 200
    NO_CONTENT = 204
    NOT_MODIFIED = 304
    BAD_REQUEST = 400
    FORBIDDEN = 403
    NOT_FOUND = 404
    METHOD_NOT_ALLOWED = 405
    CONFLICT = 409
    REQUEST_ENTITY_TOO_LARGE = 413
    URI_TOO_LONG = 414
    UNSUPPORTED_MEDIA_TYPE = 415
    REQUEST_HEADER_FIELDS_TOO_LARGE = 431
    INTERNAL_SERVER_ERROR = 500
    NOT_IMPLEMENTED = 501
    SERVICE_UNAVAILABLE = 503


_STATUS_PHRASES: Dict[int, str] = {
    200: "OK",
    202: "Accepted",
    204: "No Content",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Payload Too Large",
    414: "URI Too Long",
    415: "Unsupported Media Type",
    422: "Unprocessable Content",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    501: "Not Implemented",
    503: "Service Unavailable",
}

_LOGGER: Any = None
_SERVER_CACHE_LOCK = threading.Lock()
_STATIC_FILE_CACHE: Dict[str, Tuple[Any, ...]] = {}
_MANIFEST_CACHE: Dict[str, Tuple[int, int, Optional[Dict[str, Any]]]] = {}
_RECENT_WORK_INFLIGHT: Dict[Tuple[Any, ...], Tuple[threading.Event, List[Optional[Dict[str, Any]]]]] = {}
_MANAGE_BASE_INFLIGHT: Dict[Tuple[Any, ...], Tuple[threading.Event, List[Optional[Tuple[Any, ...]]]]] = {}
_MAX_STATIC_CACHE_ENTRIES = 256

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4318
MAX_POST_BODY_BYTES = 1024 * 1024
MAX_INSPECT_POST_BODY_BYTES = 16 * 1024 * 1024
MAX_OBSERVABILITY_EVENTS_BODY_BYTES = 64 * 1024
MAX_OBSERVABILITY_SETTINGS_BODY_BYTES = 16 * 1024
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_STATIC_DIR = REPO_ROOT / "web" / "dist"


def _max_post_body_bytes(path: str) -> int:
    if path == "/api/skills/inspect":
        return MAX_INSPECT_POST_BODY_BYTES
    if path == "/api/observability/events":
        return MAX_OBSERVABILITY_EVENTS_BODY_BYTES
    if path == "/api/observability/settings":
        return MAX_OBSERVABILITY_SETTINGS_BODY_BYTES
    return MAX_POST_BODY_BYTES

_STATIC_MIME_TYPES: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".wasm": "application/wasm",
}

_SECRET_NAME_PATTERNS = (
    ".env", ".env.*", ".netrc", ".npmrc", ".pypirc", "id_rsa", "id_rsa.*", "id_ed25519", "id_ed25519.*",
    "id_ecdsa", "id_dsa", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*secret*.json", "*secret*.yaml",
    "*secret*.yml", "*credential*.json", "oauth_creds.json", "token.json", "auth.json", "service-account*.json",
)
_BLOCKED_DIR_PARTS = {".ssh", ".aws", ".gnupg", ".kube"}
_BINARY_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".pb", ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".gz", ".tar", ".wasm"}


def _get_logger() -> Any:
    global _LOGGER
    if _LOGGER is None:
        import logging
        _LOGGER = logging.getLogger("lens_data.server")
    return _LOGGER


def _get_sqlite_error() -> type:
    import sqlite3
    return sqlite3.Error


def urlparse(url: str) -> Any:
    from urllib.parse import urlparse as _up
    return _up(url)


def parse_qs(qs: str, *, keep_blank_values: bool = False) -> Dict[str, List[str]]:
    from urllib.parse import parse_qs as _pqs
    return _pqs(qs, keep_blank_values=keep_blank_values)


def unquote(text: str) -> str:
    if "%" not in text:
        return text
    from urllib.parse import unquote as _uq
    return _uq(text)


def _split_path_query(raw_path: str) -> Tuple[str, Dict[str, List[str]]]:
    if raw_path.startswith("/") and "?" not in raw_path and "#" not in raw_path:
        return raw_path, {}
    parsed = urlparse(raw_path)
    # Browser routing distinguishes an empty marker (e.g. ?replay) from
    # its absence. Preserve the existing API query semantics separately.
    return parsed.path or "/", parse_qs(parsed.query, keep_blank_values=not parsed.path.startswith("/api/")) if parsed.query else {}


def load_settings(*args: Any, **kwargs: Any) -> Any:
    from .settings import load_settings as _ls
    return _ls(*args, **kwargs)


def scan_workspaces(*args: Any, **kwargs: Any) -> Any:
    from .config_scanner import scan_workspaces as _sw
    return _sw(*args, **kwargs)


def scan_global_baseline(*args: Any, **kwargs: Any) -> Any:
    from .config_scanner import scan_global_baseline as _sgb
    return _sgb(*args, **kwargs)


def cached_run_audit(*args: Any, **kwargs: Any) -> Any:
    from .session_store import cached_run_audit as _cra
    return _cra(*args, **kwargs)


def is_valid_session_id(sid: str) -> bool:
    from .session_store import is_valid_session_id as _iv
    return _iv(sid)


def to_file_url(path: pathlib.Path) -> str:
    from .schema import to_file_url as _tfu
    return _tfu(path)


def resolve_agent_lens_home(agent_lens_home: Optional[pathlib.Path] = None) -> pathlib.Path:
    from .runtime_paths import resolve_agent_lens_home as _ralh
    return _ralh(agent_lens_home)


def resolve_repo_root(repo: Any = None) -> pathlib.Path:
    from .runtime_paths import resolve_repo_root as _rrr
    return _rrr(repo)


def _invalidate_manage_post_caches() -> None:
    from . import audit as audit_mod
    from .config_scanner import invalidate_config_scanner_cache
    from .session_store import invalidate_session_store_caches
    from .skill_manager import invalidate_manage_inventory_cache

    invalidate_config_scanner_cache()
    inv_audit = getattr(audit_mod, "invalidate_audit_cache", None)
    if callable(inv_audit):
        inv_audit()
    invalidate_manage_inventory_cache()
    invalidate_session_store_caches()


class _LazySessionStore:
    """Defer importing heavy session_store dependencies until first store method call."""

    def __init__(
        self,
        *,
        home_dir: pathlib.Path,
        code_root: pathlib.Path,
        global_agents_dir: pathlib.Path,
        gemini_dir: pathlib.Path,
    ) -> None:
        self.home_dir = home_dir
        self.code_root = code_root
        self.global_agents_dir = global_agents_dir
        self.gemini_dir = gemini_dir
        self._lock = threading.Lock()
        self._real: Optional[Any] = None

    def _ensure(self) -> Any:
        if self._real is None:
            with self._lock:
                if self._real is None:
                    from .session_store import SessionStore as _SessionStore

                    self._real = _SessionStore(
                        home_dir=self.home_dir,
                        code_root=self.code_root,
                        global_agents_dir=self.global_agents_dir,
                        gemini_dir=self.gemini_dir,
                    )
        return self._real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ensure(), name)


def _is_within_root(target_real: str, root_real: str) -> bool:
    if not root_real:
        return False
    norm = root_real.rstrip(os.sep)
    return target_real == norm or target_real.startswith(norm + os.sep)


def _is_secret_path(path_obj: pathlib.Path) -> bool:
    if any(p.lower() in _BLOCKED_DIR_PARTS for p in path_obj.parts):
        return True
    import fnmatch

    name_low = path_obj.name.lower()
    return any(fnmatch.fnmatch(name_low, pat) for pat in _SECRET_NAME_PATTERNS)


def _repo_extra_paths(repo_path: Optional[pathlib.Path]) -> Optional[List[pathlib.Path]]:
    return [pathlib.Path(repo_path).expanduser()] if repo_path is not None else None


def _allowed_preview_roots(
    store: SessionStore,
    skill_manager: Optional[SkillManager] = None,
    repo_path: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> List[str]:
    cfg = load_settings(home_dir=store.home_dir)
    store_root = skill_manager.store_dir if skill_manager is not None else cfg.store_dir
    bases: List[Any] = [
        store.gemini_dir,
        store.global_agents_dir,
        store.home_dir / ".codex" / "memories",
        store.code_root / "outputs",
        store_root,
        resolve_agent_lens_home(agent_lens_home) / "worktrees",
    ]
    if repo_path is not None:
        bases.append(pathlib.Path(repo_path).expanduser())
    bases.extend(ws.get("fullPath") or "" for ws in scan_workspaces(store.home_dir, store.code_root, store.gemini_dir, extra_paths=_repo_extra_paths(repo_path)))
    roots: List[str] = []
    for base in bases:
        if not base:
            continue
        try:
            roots.append(os.path.realpath(str(base)))
        except OSError:
            continue
    return list(dict.fromkeys(roots))


def preview_file(
    raw_path: str,
    store: SessionStore,
    max_lines: Optional[int] = None,
    skill_manager: Optional[SkillManager] = None,
    repo_path: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
    *,
    start_line: int = 1,
) -> Tuple[int, Dict[str, Any]]:
    """Strict allowlist read-only preview for L2 Inspector."""
    if not raw_path or "\x00" in raw_path:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_path"}
    if not raw_path.startswith("/"):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "absolute_path_required"}
    if _is_secret_path(pathlib.Path(raw_path)):
        return HTTPStatus.FORBIDDEN, {"ok": False, "error": "secret_path_blocked"}
    try:
        real_str = os.path.realpath(raw_path)
        real_path = pathlib.Path(real_str)
    except OSError:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "unresolvable_path"}
    if _is_secret_path(real_path):
        return HTTPStatus.FORBIDDEN, {"ok": False, "error": "secret_path_blocked"}
    if not any(_is_within_root(real_str, r) for r in _allowed_preview_roots(store, skill_manager, repo_path, agent_lens_home)):
        return HTTPStatus.FORBIDDEN, {"ok": False, "error": "path_outside_allowlist"}
    try:
        if not real_path.is_file():
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": "file_not_found"}
    except OSError:
        return HTTPStatus.FORBIDDEN, {"ok": False, "error": "permission_denied"}
    if real_path.suffix.lower() in _BINARY_SUFFIXES:
        return HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"ok": False, "error": "binary_file_not_supported"}

    cfg = load_settings(home_dir=store.home_dir)
    clamped = max(1, min(cfg.preview_lines if max_lines is None else int(max_lines), cfg.max_preview_lines))
    eff_start = max(1, int(start_line))
    max_chars = 64 * 1024
    try:
        with real_path.open("rb") as bfh:
            if b"\x00" in bfh.read(2048):
                return HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"ok": False, "error": "binary_file_not_supported"}
        collected: List[str] = []
        total_lines = 0
        chars_so_far = 0
        char_budget_hit = False
        with real_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_ln in fh:
                total_lines += 1
                if total_lines < eff_start or len(collected) >= clamped or char_budget_hit:
                    continue
                ln = raw_ln.rstrip("\r\n")
                if chars_so_far + len(ln) + 1 > max_chars:
                    rem = max(0, max_chars - chars_so_far)
                    if rem > 0:
                        collected.append(ln[:rem] + "...")
                    char_budget_hit = True
                else:
                    collected.append(ln)
                    chars_so_far += len(ln) + 1
        eff_end = (eff_start + len(collected) - 1) if collected else 0
        return HTTPStatus.OK, {
            "ok": True, "path": str(real_path), "fileUrl": to_file_url(real_path),
            "totalLines": total_lines, "startLine": eff_start, "endLine": eff_end,
            "truncated": eff_start > 1 or eff_end < total_lines or char_budget_hit,
            "content": "\n".join(collected),
        }
    except PermissionError:
        return HTTPStatus.FORBIDDEN, {"ok": False, "error": "permission_denied"}
    except OSError:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "read_failed"}


_STRICT_OPTION2_EXACT_PATHS = frozenset({
    "/api/architecture",
    "/api/activity/failures",
    "/api/answers/session",
    "/api/conversations/compactions",
    "/api/conversations/recap",
    "/api/matters/learning",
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
    "/api/usage",
    "/api/usage/day",
    "/api/usage/summary",
    "/api/usage/pricing",
    "/api/checkup",
    "/api/checkup/run",
    "/api/checkup/suppress",
    "/api/checkup/unsuppress",
    "/api/checkup/handoff",
    "/api/workspace-artifacts",
    "/api/observability/summary",
    "/api/observability/export",
    "/api/observability/events",
    "/api/observability/settings",
})

_OBSERVABILITY_ALLOWED_METHODS: Dict[str, Tuple[FrozenSet[str], str]] = {
    "/api/observability/summary": (frozenset({"GET", "HEAD", "OPTIONS"}), "GET, HEAD, OPTIONS"),
    "/api/observability/export": (frozenset({"GET", "HEAD", "OPTIONS"}), "GET, HEAD, OPTIONS"),
    "/api/observability/events": (frozenset({"POST", "OPTIONS"}), "POST, OPTIONS"),
    "/api/observability/settings": (frozenset({"POST", "OPTIONS"}), "POST, OPTIONS"),
}


_MATTER_GOAL_ACTION_SUFFIXES = (
    "/goal",
    "/goal-enable",
    "/goal-bind",
    "/goal-save",
    "/goal-unbind",
    "/side-effects",
    "/side-effects-decide",
)


def _parse_matter_goal_route(path: str) -> Optional[Tuple[str, str]]:
    if not path.startswith("/api/matters/"):
        return None
    rest = path[len("/api/matters/") :]
    if "/" not in rest:
        return None
    parts = rest.split("/")
    if len(parts) != 2:
        return None
    code = unquote(parts[0]).strip()
    action = parts[1].strip()
    if not code or f"/{action}" not in _MATTER_GOAL_ACTION_SUFFIXES:
        return None
    return code, action


def _is_strict_option2_path(path: str) -> bool:
    return (
        path in _STRICT_OPTION2_EXACT_PATHS
        or path == "/api/intake"
        or path.startswith("/api/intake/")
        or _parse_matter_goal_route(path) is not None
    )


def _is_sensitive_matter_path(path: str, verb: str = "") -> bool:
    if not (path == "/api/matters" or path.startswith("/api/matters/")):
        return False
    return verb.upper() in ("POST", "OPTIONS")


def _uses_no_cors_strict_policy(path: str, verb: str = "") -> bool:
    return (
        _is_strict_option2_path(path)
        or _is_sensitive_matter_path(path, verb=verb)
    )


def _is_loopback_peer(client_address: str) -> bool:
    raw = str(client_address or "").strip()
    if not raw:
        return False
    if raw in ("127.0.0.1", "::1", "::ffff:127.0.0.1") or raw.lower() == "localhost":
        return True
    import ipaddress

    try:
        ip = ipaddress.ip_address(raw)
        if getattr(ip, "ipv4_mapped", None) is not None:
            return bool(ip.ipv4_mapped.is_loopback)
        return bool(ip.is_loopback)
    except ValueError:
        return False


def _is_localhost_origin(origin: str) -> bool:
    if not origin:
        return True
    try:
        p = urlparse(origin)
        return p.scheme in ("http", "https") and (p.hostname or "").lower() in ("127.0.0.1", "localhost")
    except ValueError:
        return False


def _is_localhost_host(host: str) -> bool:
    if not host:
        return True
    h = host.strip().lower()
    if not h or h.startswith("[") or "@" in h or any(c.isspace() for c in h):
        return False
    parts = h.split(":", 1)
    if parts[0] not in ("127.0.0.1", "localhost"):
        return False
    if len(parts) == 2 and (not parts[1].isdigit() or not (1 <= int(parts[1]) <= 65535)):
        return False
    return True


def _cors_headers(origin: str) -> Dict[str, str]:
    headers = {
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Request-Id, traceparent",
        "Access-Control-Expose-Headers": "X-Request-Id, traceparent, Server-Timing",
        "Vary": "Origin",
    }
    if origin and _is_localhost_origin(origin):
        headers["Access-Control-Allow-Origin"] = origin
    return headers


def _is_strict_same_local_origin(
    host: str,
    origin: str,
    *,
    require_origin_for_mutation: bool = False,
    local_token: str = "",
    expected_local_token: str = "",
    sec_fetch_site: str = "",
) -> bool:
    if not host or not _is_localhost_host(host):
        return False
    sfs = str(sec_fetch_site or "").strip().lower()
    if sfs and sfs not in ("same-origin", "none"):
        return False
    if origin:
        try:
            p = urlparse(origin)
        except ValueError:
            return False
        if p.scheme != "http" or "@" in p.netloc or (p.path not in ("", "/")) or p.query or p.fragment:
            return False
        return p.netloc.lower() == host.strip().lower()
    if require_origin_for_mutation:
        if not (expected_local_token and local_token):
            return False
        import hmac

        return hmac.compare_digest(str(local_token), str(expected_local_token))
    return True


def _json_response_no_cors(status: int, payload: Dict[str, Any]) -> Tuple[int, Dict[str, str], bytes]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
        "Vary": "Origin",
        "Content-Length": str(len(body)),
    }
    return int(status), headers, body


def _strict_bool(payload: Dict[str, Any], key: str, default: bool) -> bool:
    if key not in payload:
        return default
    val = payload[key]
    if not isinstance(val, bool):
        raise LensApiError(
            "invalid_boolean_field",
            f"Field '{key}' must be a JSON boolean (true or false).",
            status_code=400,
        )
    return val


def _json_bytes_response(status: int, body: bytes, origin: str = "") -> Tuple[int, Dict[str, str], bytes]:
    headers = {**_cors_headers(origin), "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", "Content-Length": str(len(body))}
    return int(status), headers, body


def _json_response(status: int, payload: Dict[str, Any], origin: str = "") -> Tuple[int, Dict[str, str], bytes]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _json_bytes_response(status, body, origin=origin)


def _api_error_response(exc: LensApiError, origin: str = "") -> Tuple[int, Dict[str, str], bytes]:
    return _json_response(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra}, origin=origin)


def _accepts_gzip(accept_encoding: str) -> bool:
    if not accept_encoding:
        return False
    low = accept_encoding.lower()
    if "gzip" not in low:
        return False
    for part in low.split(","):
        tok = part.strip()
        if not tok:
            continue
        segs = tok.split(";")
        enc = segs[0].strip()
        if enc != "gzip":
            continue
        q = 1.0
        for param in segs[1:]:
            p = param.strip()
            if p.startswith("q="):
                try:
                    q = float(p[2:].strip())
                except ValueError:
                    q = 0.0
        return q > 0.0
    return False


def _gzip_bytes(data: bytes, level: int = 1) -> bytes:
    comp = zlib.compressobj(level, zlib.DEFLATED, 31)
    return comp.compress(data) + comp.flush()


def _merge_vary(primary: str, extra: str = "") -> str:
    seen: List[str] = []
    seen_low: set = set()
    for raw in (primary, extra):
        if not raw:
            continue
        for part in raw.split(","):
            tok = part.strip()
            if tok and tok.lower() not in seen_low:
                seen.append(tok)
                seen_low.add(tok.lower())
    return ", ".join(seen)


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match or not etag:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    target = etag[2:] if etag.startswith("W/") else etag
    for part in raw.split(","):
        cand = part.strip()
        if cand.startswith("W/"):
            cand = cand[2:]
        if cand == target:
            return True
    return False


def _guess_content_type(path_str: str) -> str:
    ext = os.path.splitext(path_str)[1].lower()
    fast = _STATIC_MIME_TYPES.get(ext)
    if fast is not None:
        return fast
    import mimetypes

    ctype = mimetypes.guess_type(path_str)[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype in ("application/javascript", "application/json", "image/svg+xml"):
        ctype = f"{ctype}; charset=utf-8"
    return ctype


def _is_compressible_ctype(ctype: str) -> bool:
    low = ctype.lower().split(";", 1)[0].strip()
    return low.startswith("text/") or low in (
        "application/javascript",
        "text/javascript",
        "application/json",
        "image/svg+xml",
        "application/xml",
    )


def _is_safe_asset_href(href: str) -> bool:
    if not href.startswith("/assets/") or len(href) > 256 or ".." in href:
        return False
    for ch in href:
        if not (ch.isalnum() or ch in "/._-"):
            return False
    return True


def _load_vite_manifest(static_dir: pathlib.Path) -> Tuple[Tuple[int, int], Optional[Dict[str, Any]]]:
    manifest_path = static_dir / ".vite" / "manifest.json"
    m_str = str(manifest_path)
    try:
        st = os.stat(m_str)
        sig = (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (0, 0), None
    with _SERVER_CACHE_LOCK:
        hit = _MANIFEST_CACHE.get(m_str)
    if hit is not None and hit[:2] == sig:
        return sig, hit[2]
    try:
        parsed = json.loads(manifest_path.read_bytes().decode("utf-8"))
        manifest: Optional[Dict[str, Any]] = parsed if isinstance(parsed, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        manifest = None
    with _SERVER_CACHE_LOCK:
        if len(_MANIFEST_CACHE) >= 16:
            _MANIFEST_CACHE.clear()
        _MANIFEST_CACHE[m_str] = (sig[0], sig[1], manifest)
    return sig, manifest


def _route_manifest_entries(req_path: str, query: Mapping[str, List[str]]) -> Tuple[str, Tuple[str, ...]]:
    clean = (req_path or "/").rstrip("/") or "/"
    mock_state = _q1(query, "mockState").strip()
    view = _q1(query, "view").strip()
    if clean == "/matters" or clean.startswith("/matters/"):
        if "replay" in query and not mock_state:
            return "matters:replay", ("src/components/ReplayView.tsx",)
        if view == "intake":
            return "matters:intake", ("src/components/intake/IntakeView.tsx",)
        if _q1(query, "matter").strip():
            return "matters:detail", ("src/components/MattersView.tsx", "src/components/goals/MatterGoalPanel.tsx")
        return "matters:default", ("src/components/MattersView.tsx",)
    if clean == "/sessions" or clean.startswith("/sessions/"):
        if _q1(query, "diagnose").strip() == "1" or mock_state:
            return "sessions:diagnose", ("src/components/ConversationArchive.tsx", "src/components/SessionsWorkspace.tsx")
        return "sessions", ("src/components/ConversationArchive.tsx",)
    if clean == "/manage" or clean.startswith("/manage/"):
        return "manage", ("src/components/ManageView.tsx",)
    if clean == "/guide" or clean.startswith("/guide/"):
        return "guide", ("src/components/GuideView.tsx",)
    # Keep the bucket distinct for every entry set used by resolveRouteChunkKeys.
    view = view.lower()
    if view in ("ask", "run") or (not view and "mockState" not in query):
        return "overview:ask", ("src/components/ask/AskWorkspace.tsx",)
    if view == "usage":
        return "overview:usage", ("src/components/Overview.tsx", "src/components/usage/UsageDashboard.tsx")
    if view == "activity" or mock_state:
        return "overview:activity", ("src/components/Overview.tsx", "src/components/OverviewActivity.tsx")
    return "overview:recent", ("src/components/Overview.tsx", "src/components/LiveRecent.tsx")


def _collect_manifest_preload_hrefs(manifest: Dict[str, Any], entry_keys: Sequence[str]) -> List[str]:
    visited: set = set()
    hrefs: List[str] = []
    seen_hrefs: set = set()

    def _walk(key: str) -> None:
        if key in visited:
            return
        visited.add(key)
        entry = manifest.get(key)
        if not isinstance(entry, dict):
            return
        for imp in entry.get("imports") or ():
            if isinstance(imp, str):
                _walk(imp)
        file_rel = entry.get("file")
        if isinstance(file_rel, str) and (file_rel.endswith(".js") or file_rel.endswith(".mjs")):
            href = "/" + file_rel.lstrip("/")
            if _is_safe_asset_href(href) and href not in seen_hrefs:
                seen_hrefs.add(href)
                hrefs.append(href)

    for root_key in ("index.html", *entry_keys):
        _walk(root_key)
    return hrefs


def _inject_modulepreload(raw_html: bytes, manifest: Optional[Dict[str, Any]], entry_keys: Sequence[str]) -> bytes:
    if not manifest:
        return raw_html
    hrefs = _collect_manifest_preload_hrefs(manifest, entry_keys)
    if not hrefs:
        return raw_html
    tags: List[str] = []
    for href in hrefs:
        h_bytes = href.encode("ascii")
        if (
            (b'href="' + h_bytes + b'"') in raw_html
            or (b"href='" + h_bytes + b"'") in raw_html
            or (b'src="' + h_bytes + b'"') in raw_html
            or (b"src='" + h_bytes + b"'") in raw_html
        ):
            continue
        tags.append(f'<link rel="modulepreload" crossorigin href="{href}" />')
    if not tags:
        return raw_html
    inject_bytes = ("\n    " + "\n    ".join(tags) + "\n  ").encode("utf-8")
    low = raw_html.lower()
    idx = low.find(b"</head>")
    if idx < 0:
        return raw_html
    return raw_html[:idx] + inject_bytes + raw_html[idx:]


def _static_response(
    req_path: str,
    static_dir: Optional[pathlib.Path],
    origin: str = "",
    query: Optional[Mapping[str, List[str]]] = None,
    *,
    accept_gzip: bool = False,
    if_none_match: str = "",
) -> Tuple[int, Dict[str, str], bytes]:
    if static_dir is None or not static_dir.is_dir():
        return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "static_dist_not_built", "hint": "Run cd web && npm run build or use Vite dev server"}, origin=origin)
    root_real = os.path.realpath(str(static_dir))
    rel = unquote(req_path).lstrip("/")
    try:
        cand_real = os.path.realpath(str((static_dir / rel) if rel else (static_dir / "index.html")))
    except OSError:
        return _json_response(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_static_path"}, origin=origin)
    if not _is_within_root(cand_real, root_real):
        return _json_response(HTTPStatus.FORBIDDEN, {"ok": False, "error": "static_path_forbidden"}, origin=origin)
    target = pathlib.Path(cand_real) if os.path.isfile(cand_real) else (static_dir / "index.html")
    if not target.is_file():
        return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "file_not_found"}, origin=origin)
    target_str = str(target)
    try:
        st = os.stat(target_str)
        sig = (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return _json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "static_read_failed"}, origin=origin)

    is_index = target.name == "index.html"
    assets_root = os.path.join(root_real, "assets")
    is_hashed_asset = (not is_index) and _is_within_root(target_str, assets_root)

    if is_index:
        manifest_sig, manifest = _load_vite_manifest(static_dir)
        route_bucket, entry_keys = _route_manifest_entries(req_path, query or {})
        cache_key = f"{target_str}\x00{route_bucket}"
        cache_sig = (sig[0], sig[1], manifest_sig[0], manifest_sig[1])
        with _SERVER_CACHE_LOCK:
            hit = _STATIC_FILE_CACHE.get(cache_key)
        if hit is not None and hit[0] == cache_sig:
            ctype, data, gz_data = hit[1], hit[2], hit[3]
        else:
            try:
                raw_html = target.read_bytes()
            except OSError:
                return _json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "static_read_failed"}, origin=origin)
            ctype = "text/html; charset=utf-8"
            data = _inject_modulepreload(raw_html, manifest, entry_keys)
            gz_cand = _gzip_bytes(data, level=6) if len(data) > 256 else None
            gz_data = gz_cand if (gz_cand is not None and len(gz_cand) < len(data)) else None
            with _SERVER_CACHE_LOCK:
                if len(_STATIC_FILE_CACHE) >= _MAX_STATIC_CACHE_ENTRIES:
                    _STATIC_FILE_CACHE.clear()
                _STATIC_FILE_CACHE[cache_key] = (cache_sig, ctype, data, gz_data)
        use_gz = bool(accept_gzip and gz_data is not None)
        out_bytes = gz_data if use_gz else data
        assert out_bytes is not None
        headers: Dict[str, str] = {
            "Content-Type": ctype,
            "Cache-Control": "no-cache",
            "Vary": "Accept-Encoding",
            "Content-Length": str(len(out_bytes)),
        }
        if use_gz:
            headers["Content-Encoding"] = "gzip"
        return int(HTTPStatus.OK), headers, out_bytes

    with _SERVER_CACHE_LOCK:
        hit = _STATIC_FILE_CACHE.get(target_str)
    if hit is not None and hit[0] == sig:
        ctype, data, gz_data = hit[1], hit[2], hit[3]
    else:
        try:
            data = target.read_bytes()
        except OSError:
            return _json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "static_read_failed"}, origin=origin)
        ctype = _guess_content_type(target_str)
        gz_data = None
        if _is_compressible_ctype(ctype) and 256 < len(data) <= 4 * 1024 * 1024:
            gz_cand = _gzip_bytes(data, level=6)
            if len(gz_cand) < len(data):
                gz_data = gz_cand
        if len(data) <= 4 * 1024 * 1024:
            with _SERVER_CACHE_LOCK:
                if len(_STATIC_FILE_CACHE) >= _MAX_STATIC_CACHE_ENTRIES:
                    _STATIC_FILE_CACHE.clear()
                _STATIC_FILE_CACHE[target_str] = (sig, ctype, data, gz_data)

    use_gz = bool(accept_gzip and gz_data is not None)
    if is_hashed_asset:
        etag = f'"{sig[0]:x}-{sig[1]:x}-gz"' if use_gz else f'"{sig[0]:x}-{sig[1]:x}"'
        if if_none_match and _etag_matches(if_none_match, etag):
            return int(HTTPStatus.NOT_MODIFIED), {
                "Cache-Control": "public, max-age=31536000, immutable",
                "ETag": etag,
                "Vary": "Accept-Encoding",
            }, b""
        out_bytes = gz_data if use_gz else data
        assert out_bytes is not None
        headers = {
            "Content-Type": ctype,
            "Cache-Control": "public, max-age=31536000, immutable",
            "ETag": etag,
            "Vary": "Accept-Encoding",
            "Content-Length": str(len(out_bytes)),
        }
        if use_gz:
            headers["Content-Encoding"] = "gzip"
        return int(HTTPStatus.OK), headers, out_bytes

    out_bytes = gz_data if use_gz else data
    assert out_bytes is not None
    headers = {
        "Content-Type": ctype,
        "Vary": "Accept-Encoding",
        "Content-Length": str(len(out_bytes)),
    }
    if use_gz:
        headers["Content-Encoding"] = "gzip"
    return int(HTTPStatus.OK), headers, out_bytes


def _overview_singleflight(home_dir: pathlib.Path) -> Dict[str, Any]:
    """Coalesce concurrent in-flight reading_context.overview calls (no post-completion TTL cache)."""
    from . import reading_context

    flight_key = (str(home_dir),)
    is_owner = False
    wait_ev: Optional[threading.Event] = None
    flight_slot: Optional[List[Optional[Dict[str, Any]]]] = None
    with _SERVER_CACHE_LOCK:
        existing = _RECENT_WORK_INFLIGHT.get(flight_key)
        if existing is None:
            wait_ev = threading.Event()
            flight_slot = [None]
            _RECENT_WORK_INFLIGHT[flight_key] = (wait_ev, flight_slot)
            is_owner = True
        else:
            wait_ev, flight_slot = existing
    if not is_owner and wait_ev is not None and flight_slot is not None:
        wait_ev.wait(timeout=8.0)
        if flight_slot[0] is not None:
            return flight_slot[0]
    try:
        with trace_span("recent_work.overview"):
            result = reading_context.overview(home_dir)
        if is_owner and flight_slot is not None:
            flight_slot[0] = result
        return result
    finally:
        if is_owner:
            with _SERVER_CACHE_LOCK:
                done_rw = _RECENT_WORK_INFLIGHT.pop(flight_key, None)
            if done_rw is not None:
                done_rw[0].set()


def _get_manage_base_context(
    store: SessionStore,
    skill_manager: Optional[SkillManager],
    repo_path: Optional[pathlib.Path],
) -> Tuple[Any, Any, Any]:
    """Coalesce concurrent in-flight Stage 1 + Stage 2 base inventory builds (no post-completion cache)."""
    flight_key = (id(store), str(store.home_dir), str(repo_path or ""), id(skill_manager) if skill_manager is not None else 0)
    is_owner = False
    wait_ev: Optional[threading.Event] = None
    flight_slot: Optional[List[Optional[Tuple[Any, ...]]]] = None
    with _SERVER_CACHE_LOCK:
        existing = _MANAGE_BASE_INFLIGHT.get(flight_key)
        if existing is None:
            wait_ev = threading.Event()
            flight_slot = [None]
            _MANAGE_BASE_INFLIGHT[flight_key] = (wait_ev, flight_slot)
            is_owner = True
        else:
            wait_ev, flight_slot = existing
    if not is_owner and wait_ev is not None and flight_slot is not None:
        wait_ev.wait(timeout=15.0)
        if flight_slot[0] is not None:
            return flight_slot[0]
    try:
        with trace_span("manage.base_context"):
            manager = _make_manager(store, skill_manager)
            global_baseline = scan_global_baseline(home_dir=store.home_dir, gemini_dir=store.gemini_dir, global_agents_dir=store.global_agents_dir, code_root=store.code_root)
            workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir, extra_paths=_repo_extra_paths(repo_path))
            findings = cached_run_audit(home_dir=store.home_dir, code_root=store.code_root, global_agents_dir=store.global_agents_dir, gemini_dir=store.gemini_dir, workspaces=workspaces)
            base_inv = manager.get_manage_inventory(workspaces, global_baseline, findings, _no_copy=True)
            res = (manager, workspaces, base_inv)
        if is_owner and flight_slot is not None:
            flight_slot[0] = res
        return res
    finally:
        if is_owner:
            with _SERVER_CACHE_LOCK:
                done_mb = _MANAGE_BASE_INFLIGHT.pop(flight_key, None)
            if done_mb is not None:
                done_mb[0].set()


def _extract_manage_telemetry_delta(
    store: SessionStore,
    workspaces: Sequence[Any],
    base_inv: Mapping[str, Any],
    repo_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    with trace_span("manage.usage_telemetry"):
        return _extract_manage_telemetry_delta_inner(store, workspaces, base_inv, repo_path=repo_path)


def _extract_manage_telemetry_delta_inner(
    store: SessionStore,
    workspaces: Sequence[Any],
    base_inv: Mapping[str, Any],
    repo_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    from . import skill_manager as skill_manager_mod

    helper = getattr(skill_manager_mod, "get_manage_usage_telemetry", None)
    if callable(helper):
        return helper(store, workspaces, base_inv, default_repo_path=repo_path)

    from .schema import slugify_id

    known_slugs = [str(sk.get("slug") or "") for sk in (base_inv.get("skills") or ()) if sk.get("slug")]
    mcp_aliases: Dict[str, str] = {}
    for m in base_inv.get("mcpServers") or ():
        if not isinstance(m, dict):
            continue
        canon = str(m.get("name") or m.get("title") or "").replace("MCP · ", "").strip().lower()
        if not canon:
            continue
        p_own = str(m.get("pluginName") or "").strip().lower()
        for cand in (canon, canon.replace("-", "_"), canon.replace("_", "-"), p_own, p_own.replace("-", "_")):
            if cand:
                mcp_aliases[cand] = canon
    usage_tel = store.get_config_usage_telemetry(workspaces, known_skill_slugs=known_slugs, mcp_server_aliases=mcp_aliases)
    empty_u = {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}}
    total_s = int(usage_tel.get("totalSessions") or 0)
    running_s = int(usage_tel.get("runningSessions") or 0)
    ws_tel = usage_tel.get("workspaces") if isinstance(usage_tel.get("workspaces"), dict) else {}
    sk_tel = usage_tel.get("skills") if isinstance(usage_tel.get("skills"), dict) else {}
    mcp_tel = usage_tel.get("mcp") if isinstance(usage_tel.get("mcp"), dict) else {}

    ws_out: Dict[str, Dict[str, Any]] = {}
    for w in base_inv.get("workspaces") or ():
        wid = str(w.get("id") or "")
        if not wid:
            continue
        wt = ws_tel.get(wid)
        wt_d = wt if isinstance(wt, dict) else {}
        ws_out[wid] = {
            "sessionCount": int(wt_d.get("sessionCount") or 0),
            "runningSessionCount": int(wt_d.get("runningSessionCount") or 0),
            "lastActiveIso": str(wt_d.get("lastActiveIso") or ""),
        }
    skills_by_id: Dict[str, Dict[str, Any]] = {}
    for sk in base_inv.get("skills") or ():
        sk_id = str(sk.get("id") or "")
        slug = str(sk.get("slug") or "")
        u_sk = sk_tel.get(slug.lower()) or sk_tel.get(slugify_id(slug)) or dict(empty_u)
        if sk_id:
            skills_by_id[sk_id] = u_sk
    mcp_by_id: Dict[str, Dict[str, Any]] = {}
    for m in base_inv.get("mcpServers") or ():
        m_id = str(m.get("id") or "")
        srv_name = str(m.get("name") or m.get("title") or "").replace("MCP · ", "").strip().lower()
        p_owner = str(m.get("pluginName") or "").strip().lower()
        u_m = (
            mcp_tel.get(srv_name)
            or mcp_tel.get(slugify_id(srv_name))
            or mcp_tel.get(srv_name.replace("-", "_"))
            or (mcp_tel.get(p_owner) if p_owner else None)
            or (mcp_tel.get(slugify_id(p_owner)) if p_owner else None)
            or dict(empty_u)
        )
        if m_id:
            mcp_by_id[m_id] = u_m
    return {
        "totalSessions": total_s,
        "runningSessions": running_s,
        "usageTelemetry": {"totalSessions": total_s, "runningSessions": running_s},
        "workspaces": ws_out,
        "skills": sk_tel,
        "skillsById": skills_by_id,
        "mcp": mcp_tel,
        "mcpById": mcp_by_id,
    }


def _make_manager(store: SessionStore, skill_manager: Optional[SkillManager]) -> Any:
    if skill_manager is not None:
        return skill_manager
    from .skill_manager import SkillManager as _SkillManager

    cfg = load_settings(home_dir=store.home_dir, cli_overrides={"code_root": store.code_root})
    return _SkillManager(
        home_dir=store.home_dir, code_root=store.code_root, global_agents_dir=store.global_agents_dir,
        gemini_dir=store.gemini_dir, store_dir=cfg.store_dir, backup_root=cfg.backup_root,
    )


def _opt_str(val: Any) -> Optional[str]:
    return val.strip() if isinstance(val, str) and val.strip() else None


def _str_list(val: Any) -> Optional[List[str]]:
    return [x.strip() for x in val if isinstance(x, str) and x.strip()] if isinstance(val, list) else None


def _q1(query: Mapping[str, List[str]], key: str, default: str = "") -> str:
    return (query.get(key) or [default])[0]


def _int_or(raw: str, default: Optional[int]) -> Optional[int]:
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _sub_id(path: str, prefix: str, suffix: str = "") -> str:
    body = path[len(prefix) : (-len(suffix) if suffix else None)]
    return unquote(body).strip("/")


def _handle_manage_post(
    path: str, payload: Dict[str, Any], store: SessionStore,
    skill_manager: Optional[SkillManager], repo_path: Optional[pathlib.Path], origin: str,
) -> Tuple[int, Dict[str, str], bytes]:
    manager = _make_manager(store, skill_manager)
    workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir, extra_paths=_repo_extra_paths(repo_path))
    scopes = payload.get("scopes") if isinstance(payload.get("scopes"), dict) else {}
    agents = payload.get("agents") if isinstance(payload.get("agents"), list) else ["antigravity"]

    def _ok_or_400(res: Dict[str, Any], invalidate: bool = True) -> Tuple[int, Dict[str, str], bytes]:
        if invalidate:
            _invalidate_manage_post_caches()
        return _json_response(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res, origin=origin)

    if path == "/api/skills/inspect":
        return _ok_or_400(manager.inspect_skill_source(str(payload.get("source") or ""), workspaces=workspaces, upload=payload.get("upload") if isinstance(payload.get("upload"), dict) else None), invalidate=False)
    if path == "/api/skills/install":
        raw_sel = payload.get("selectedSubpaths")
        return _ok_or_400(manager.install_skill(
            raw_source=str(payload.get("source") or ""), scopes=scopes, agents=agents, workspaces=workspaces,
            overwrite=payload.get("overwrite") is True, exclude_in_git_info=payload.get("excludeInGitInfo") is True,
            upload_token=_opt_str(payload.get("uploadToken")),
            selected_subpaths=[str(x) for x in raw_sel if isinstance(x, str)] if isinstance(raw_sel, list) else None,
        ))
    if path == "/api/skills/mounts":
        return _ok_or_400(manager.update_skill_mounts(canonical_path=str(payload.get("canonicalPath") or ""), slug=str(payload.get("slug") or ""), scopes=scopes, agents=agents, workspaces=workspaces, exclude_in_git_info=payload.get("excludeInGitInfo") is True))
    if path == "/api/skills/sync-copies":
        return _ok_or_400(manager.sync_managed_copies(canonical_path=str(payload.get("canonicalPath") or ""), slug=str(payload.get("slug") or ""), workspaces=workspaces))
    if path == "/api/skills/uninstall":
        return _ok_or_400(manager.uninstall_skill(canonical_path=str(payload.get("canonicalPath") or ""), slug=str(payload.get("slug") or ""), remove_store=bool(payload.get("removeStore", False)), workspaces=workspaces))
    if path == "/api/skills/check-update":
        return _ok_or_400(manager.check_skill_updates(workspaces=workspaces, canonical_path=str(payload.get("canonicalPath") or ""), slug=str(payload.get("slug") or ""), check_all=bool(payload.get("checkAll", False))), invalidate=False)
    if path == "/api/skills/update":
        return _ok_or_400(manager.update_installed_skill(canonical_path=str(payload.get("canonicalPath") or ""), slug=str(payload.get("slug") or ""), workspaces=workspaces, source_url=str(payload.get("sourceUrl") or "")))
    if path == "/api/hooks/save":
        st, res = manager.save_hook(payload, workspaces)
        if st == 200:
            _invalidate_manage_post_caches()
        return _json_response(st, res, origin=origin)
    if path == "/api/rules/save":
        st, res = manager.save_rule_file(raw_path=str(payload.get("path") or ""), content=payload.get("content"), workspaces=workspaces, revision=payload.get("revision"))  # type: ignore[arg-type]
        _invalidate_manage_post_caches()
        return _json_response(st, res, origin=origin)
    if path == "/api/health/fix":
        st, res = manager.fix_audit_finding(fix_action=str(payload.get("fixAction") or ""), fix_payload=payload.get("fixPayload") if isinstance(payload.get("fixPayload"), dict) else {}, workspaces=workspaces)
        _invalidate_manage_post_caches()
        return _json_response(st, res, origin=origin)
    if path == "/api/health/fix-batch":
        fix_action = str(payload.get("fixAction") or "").strip()
        if fix_action != "remove_stale_permissions_batch":
            return _json_response(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "unsupported_batch_fix_action", "message": f"Unsupported batch fixAction: {fix_action!r}"}, origin=origin)
        raw_e = payload.get("grantEntries")
        st, res = manager.remove_stale_permissions_batch(raw_path=str(payload.get("path") or ""), grant_entries=[str(x) for x in raw_e if isinstance(x, str)] if isinstance(raw_e, list) else None, confirm=payload.get("confirm") is True)
        _invalidate_manage_post_caches()
        return _json_response(st, res, origin=origin)
    if path == "/api/bundle/import":
        return _ok_or_400(manager.import_bundle(bundle_data=payload.get("bundle"), workspaces=workspaces, dry_run=bool(payload.get("dryRun", True)), overwrite=bool(payload.get("overwrite", False))))
    return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown_api_endpoint"}, origin=origin)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {token}")


def _strict_parse_float(raw: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError("Non-finite JSON float not allowed")
    return val


def dispatch_request(
    method: str, raw_path: str, store: SessionStore,
    static_dir: Optional[pathlib.Path] = None, origin: str = "", host: str = "",
    body: bytes = b"", skill_manager: Optional[SkillManager] = None,
    body_too_large: bool = False, repo_path: Optional[pathlib.Path] = None,
    mock_only: bool = False, agent_lens_home: Optional[pathlib.Path] = None,
    client_address: str = "127.0.0.1", local_token: str = "",
    expected_local_token: str = "", sec_fetch_site: str = "",
    on_new_clearance: Optional[Callable[[], None]] = None,
    runtime_snapshot: Optional[Callable[[], dict]] = None,
    observability: Optional[ObservabilityRuntime] = None,
    request_id: str = "",
    traceparent: str = "",
    server_port: int = 0,
) -> Tuple[int, Dict[str, str], bytes]:
    """Pure in-process HTTP router used by LensRequestHandler and hermetic tests."""
    if mock_only and observability is not None and not observability.mock_only:
        raise ValueError("Cannot pass a non-mock ObservabilityRuntime to dispatch_request when mock_only=True.")
    verb_upper = str(method or "GET").upper()
    path_only, _ = _split_path_query(raw_path)
    existing_ctx = get_current_trace_context()
    suppress_disk = (
        existing_ctx.suppress_disk_write
        if existing_ctx is not None
        else (
            bool(mock_only)
            or (path_only == "/api/observability/events" and (observability is None or not observability.telemetry_enabled))
        )
    )
    created_token = None
    if existing_ctx is None:
        ctx, created_token = begin_request_context(
            method=verb_upper,
            raw_path=raw_path,
            request_id=request_id,
            traceparent=traceparent,
            suppress_disk_write=suppress_disk,
            owner_runtime=observability,
        )
    else:
        ctx = existing_ctx
    try:
        with trace_span("http.dispatch"):
            status, headers, resp_body = _dispatch_request_inner(
                method=verb_upper,
                raw_path=raw_path,
                store=store,
                static_dir=static_dir,
                origin=origin,
                host=host,
                body=body,
                skill_manager=skill_manager,
                body_too_large=body_too_large,
                repo_path=repo_path,
                mock_only=mock_only,
                agent_lens_home=agent_lens_home,
                client_address=client_address,
                local_token=local_token,
                expected_local_token=expected_local_token,
                sec_fetch_site=sec_fetch_site,
                on_new_clearance=on_new_clearance,
                runtime_snapshot=runtime_snapshot,
                observability=observability,
                server_port=server_port,
            )
        out_headers = dict(headers)
        wire_body = resp_body
        if verb_upper == "HEAD":
            if "Content-Length" not in out_headers and int(status) not in (204, 304):
                out_headers["Content-Length"] = str(len(resp_body))
            wire_body = b""
        if created_token is not None and path_only.startswith("/api/"):
            total_ms = ctx.elapsed_ms()
            out_headers["X-Request-Id"] = ctx.request_id
            out_headers["traceparent"] = ctx.traceparent
            out_headers["Server-Timing"] = format_server_timing(total_ms, ctx.spans)
            if observability is not None:
                observability.record_request(
                    ctx,
                    status=status,
                    duration_ms=total_ms,
                    bytes_out=0 if verb_upper == "HEAD" else len(wire_body),
                    resp_body=resp_body,
                    suppress_disk_logs=suppress_disk,
                )
            return status, out_headers, wire_body
        return status, out_headers, wire_body
    finally:
        if created_token is not None:
            end_request_context(created_token)


def _dispatch_request_inner(
    method: str, raw_path: str, store: SessionStore,
    static_dir: Optional[pathlib.Path] = None, origin: str = "", host: str = "",
    body: bytes = b"", skill_manager: Optional[SkillManager] = None,
    body_too_large: bool = False, repo_path: Optional[pathlib.Path] = None,
    mock_only: bool = False, agent_lens_home: Optional[pathlib.Path] = None,
    client_address: str = "127.0.0.1", local_token: str = "",
    expected_local_token: str = "", sec_fetch_site: str = "",
    on_new_clearance: Optional[Callable[[], None]] = None,
    runtime_snapshot: Optional[Callable[[], dict]] = None,
    observability: Optional[ObservabilityRuntime] = None,
    server_port: int = 0,
) -> Tuple[int, Dict[str, str], bytes]:
    if not _is_loopback_peer(client_address):
        return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "non_loopback_client_forbidden"})

    verb = method.upper()
    if verb not in ("GET", "HEAD", "POST", "OPTIONS"):
        return _json_response_no_cors(HTTPStatus.NOT_IMPLEMENTED, {"ok": False, "error": "method_not_implemented"})

    path, query = _split_path_query(raw_path)
    is_strict_opt2 = _is_strict_option2_path(path) or (
        path == "/api/conversations" and _q1(query, "view") in ("review", "turn")
    )
    is_sensitive_matter = _is_sensitive_matter_path(path, verb=verb)
    is_no_cors_route = is_strict_opt2 or is_sensitive_matter

    if verb == "OPTIONS":
        if is_no_cors_route:
            if not _is_strict_same_local_origin(host, origin, sec_fetch_site=sec_fetch_site):
                return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "strict_local_origin_required"})
            return int(HTTPStatus.NO_CONTENT), {"Cache-Control": "no-store", "Vary": "Origin", "Content-Length": "0"}, b""
        return int(HTTPStatus.NO_CONTENT), {**_cors_headers(origin), "Content-Length": "0"}, b""

    if is_strict_opt2 or is_sensitive_matter:
        if not _is_strict_same_local_origin(
            host,
            origin,
            require_origin_for_mutation=(verb == "POST"),
            local_token=local_token,
            expected_local_token=expected_local_token,
            sec_fetch_site=sec_fetch_site,
        ):
            err_code = (
                "csrf_origin_forbidden"
                if verb == "POST" and (not _is_localhost_host(host) or not _is_localhost_origin(origin))
                else "strict_local_origin_required"
            )
            return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": err_code})

    obs_methods = _OBSERVABILITY_ALLOWED_METHODS.get(path)
    if obs_methods is not None and verb not in obs_methods[0]:
        st_405, hdr_405, body_405 = _json_response_no_cors(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"ok": False, "error": "method_not_allowed"},
        )
        hdr_405["Allow"] = obs_methods[1]
        return st_405, hdr_405, body_405

    if path in ("/api/observer/status", "/api/architecture", "/api/matters/learning",
                "/api/activity/failures", "/api/conversations/compactions") and verb != "GET":
        return _json_response_no_cors(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "method_not_allowed"})

    if path == "/api/conversations/recap" and verb != "POST":
        return _json_response_no_cors(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "method_not_allowed"})

    def _get_obs() -> ObservabilityRuntime:
        if observability is not None:
            return observability
        return create_observability_runtime(
            home_dir=store.home_dir,
            agent_lens_home=agent_lens_home,
            mock_only=mock_only,
            attach_logger=False,
        )

    if verb == "POST":
        if not _is_localhost_host(host) or not _is_localhost_origin(origin):
            if is_no_cors_route:
                return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "csrf_origin_forbidden"})
            return _json_response(HTTPStatus.FORBIDDEN, {"ok": False, "error": "csrf_origin_forbidden"}, origin=origin)
        max_bytes = _max_post_body_bytes(path)
        if body_too_large or len(body) > max_bytes:
            resp_fn = _json_response_no_cors if is_no_cors_route else (lambda s, p: _json_response(s, p, origin=origin))
            return resp_fn(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "request_body_too_large"})
        try:
            payload = json.loads(body.decode("utf-8"), parse_constant=_reject_json_constant, parse_float=_strict_parse_float) if body else {}
            if not isinstance(payload, dict):
                raise ValueError("JSON object expected")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            if is_no_cors_route:
                return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json_body"})
            return _json_response(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json_body"}, origin=origin)

        if path == "/api/observability/events":
            st_ev, res_ev = _get_obs().ingest_telemetry_events(payload)
            return _json_response_no_cors(st_ev, res_ev)

        if mock_only and path == "/api/matters/import":
            try:
                dry_run_mock = _strict_bool(payload, "dryRun", False)
            except LensApiError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message})
            if dry_run_mock:
                from .matter_ledger.sync import import_legacy_text

                try:
                    imp_res = import_legacy_text(
                        None,
                        str(payload.get("content") or ""),
                        source_name=str(payload.get("sourceName") or "clipboard"),
                        dry_run=True,
                        read_existing=False,
                    )
                    return _json_response_no_cors(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "dryRun": True,
                            "importResult": {
                                "importedCount": imp_res["imported_count"],
                                "pinnedCount": imp_res["pinned_count"],
                                "waitingCount": imp_res["waiting_count"],
                                "resolvedCount": imp_res["resolved_count"],
                                "ungroundedActiveCount": imp_res["ungrounded_active_count"],
                                "skippedCount": imp_res["skipped_count"],
                                "localOnlyCount": imp_res["local_only_count"],
                                "previewTitles": imp_res["preview_titles"],
                            },
                        },
                    )
                except Exception as exc:
                    code_err = getattr(exc, "code", "ERR_IMPORT_PARSE")
                    msg_err = getattr(exc, "message", str(exc))
                    return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": code_err, "message": msg_err})
        if path == "/api/checkup/handoff" and mock_only:
            from .mock_fixtures import get_mock_checkup_handoff_payload
            raw_keys = payload.get("findingKeys") if isinstance(payload.get("findingKeys"), list) else []
            return _json_response_no_cors(HTTPStatus.OK, get_mock_checkup_handoff_payload([str(x) for x in raw_keys]))
        if mock_only and path.startswith("/api/"):
            if is_no_cors_route:
                return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "mock_only_read_only", "message": "Server is running in read-only --mock-only mode."})
            return _json_response(HTTPStatus.FORBIDDEN, {"ok": False, "error": "mock_only_read_only", "message": "Server is running in read-only --mock-only mode."}, origin=origin)
        if path == "/api/observability/settings":
            eff_backup_root = skill_manager.backup_root if skill_manager is not None else None
            st_cfg, res_cfg = _get_obs().update_settings(payload, backup_root=eff_backup_root)
            return _json_response_no_cors(st_cfg, res_cfg)
        if path == "/api/attention/ignore":
            from .attention import change_request_visibility
            status, result = change_request_visibility(store, payload, agent_lens_home=agent_lens_home)
            return _json_response_no_cors(status, result)
        if path == "/api/conversations/recap":
            from .turn_recaps import generate
            status, result = generate(store.home_dir, payload)
            return _json_response_no_cors(status, result)
        if path == "/api/conversations/sync":
            from .session_archive import sync_archive
            return _json_response(HTTPStatus.OK, sync_archive(store.home_dir), origin=origin)
        if path == "/api/usage/pricing":
            from .usage_stats import save_pricing_config
            updated = save_pricing_config(payload, home_dir=store.home_dir)
            return _json_response_no_cors(HTTPStatus.OK, {"ok": True, **updated})
        if path in ("/api/observer/install", "/api/observer/uninstall", "/api/observer/consume"):
            if path == "/api/observer/consume":
                # Reconcile before an explicit import can prune the matching pair.
                _retire_closed_ignores(store.home_dir, agent_lens_home)
                from .live_inbox import consume_live_inbox
                res_consume = consume_live_inbox(agent_lens_home=agent_lens_home)
                return _json_response_no_cors(HTTPStatus.OK if res_consume.get("ok") else HTTPStatus.CONFLICT, res_consume)
            from .observer_config import plan_or_apply_observer_install, uninstall_observer
            cfg = load_settings(home_dir=store.home_dir)
            try:
                confirmed_flag = _strict_bool(payload, "confirmed", False)
                dry_run_flag = _strict_bool(payload, "dryRun", True) if path == "/api/observer/install" else False
            except LensApiError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message})
            if path == "/api/observer/install":
                st, res_obj = plan_or_apply_observer_install(
                    str(payload.get("agent") or ""),
                    home_dir=store.home_dir,
                    backup_root=cfg.backup_root,
                    agent_lens_home=agent_lens_home,
                    dry_run=dry_run_flag,
                    confirmed=confirmed_flag,
                    expected_revision=_opt_str(payload.get("revision") or payload.get("expectedRevision")),
                )
            else:
                st, res_obj = uninstall_observer(
                    str(payload.get("agent") or ""),
                    home_dir=store.home_dir,
                    backup_root=cfg.backup_root,
                    agent_lens_home=agent_lens_home,
                    confirmed=confirmed_flag,
                    expected_revision=_opt_str(payload.get("revision") or payload.get("expectedRevision")),
                )
            if st == 200 and not dry_run_flag:
                _invalidate_manage_post_caches()
            return _json_response_no_cors(st, res_obj)
        if path == "/api/bridge/focus":
            from .bridge import focus_host_terminal
            st, res_obj = focus_host_terminal(
                adapter=str(payload.get("adapter") or "auto"),
                pane_id=str(payload.get("paneId") or ""),
                cwd=str(payload.get("cwd") or ""),
            )
            return _json_response_no_cors(st, res_obj)
        if path == "/api/checkup/run":
            from .checkup.engine import run_checkup
            raw_days = payload.get("days", 14.0)
            try:
                eff_days = max(1.0, min(90.0, float(raw_days)))
            except (TypeError, ValueError):
                eff_days = 14.0
            workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir, extra_paths=_repo_extra_paths(repo_path))
            res_chk = run_checkup(
                home_dir=store.home_dir,
                code_root=store.code_root,
                global_agents_dir=store.global_agents_dir,
                gemini_dir=store.gemini_dir,
                agent_lens_home=agent_lens_home,
                workspaces=workspaces,
                days=eff_days,
                save=True,
            )
            return _json_response_no_cors(HTTPStatus.OK, res_chk)
        if path == "/api/checkup/suppress":
            from .checkup.engine import suppress_checkup_finding
            fkey = str(payload.get("findingKey") or "").strip()
            if not fkey:
                return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing_finding_key", "message": "findingKey is required."})
            reason = str(payload.get("reason") or "").strip()
            try:
                ttl_days = max(1.0, min(180.0, float(payload.get("ttlDays", 14.0))))
            except (TypeError, ValueError):
                ttl_days = 14.0
            res_sup = suppress_checkup_finding(agent_lens_home, finding_key=fkey, reason=reason, ttl_days=ttl_days)
            return _json_response_no_cors(HTTPStatus.OK if res_sup.get("ok") else HTTPStatus.NOT_FOUND, res_sup)
        if path == "/api/checkup/unsuppress":
            from .checkup.engine import unsuppress_checkup_finding
            fkey = str(payload.get("findingKey") or "").strip()
            if not fkey:
                return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing_finding_key", "message": "findingKey is required."})
            res_unsup = unsuppress_checkup_finding(agent_lens_home, finding_key=fkey)
            return _json_response_no_cors(HTTPStatus.OK, res_unsup)
        if path == "/api/checkup/handoff":
            from .checkup.engine import verify_and_build_handoff
            raw_keys = payload.get("findingKeys")
            if not isinstance(raw_keys, list) or not raw_keys:
                return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "no_findings_selected", "message": "findingKeys must be a non-empty list."})
            res_ho = verify_and_build_handoff(agent_lens_home, [str(k) for k in raw_keys if isinstance(k, str) and k.strip()])
            return _json_response_no_cors(HTTPStatus.OK if res_ho.get("ok") else HTTPStatus.BAD_REQUEST, res_ho)
        if path == "/api/intake" or path.startswith("/api/intake/"):
            from .intake.http_api import handle_intake_post
            st, res_obj = handle_intake_post(
                path,
                payload,
                home_dir=store.home_dir,
                code_root=store.code_root,
                gemini_dir=store.gemini_dir,
                repo_path=repo_path,
                agent_lens_home=agent_lens_home,
            )
            return _json_response_no_cors(st, res_obj)
        if path == "/api/matters" or path.startswith("/api/matters/"):
            goal_route = _parse_matter_goal_route(path)
            if goal_route is not None:
                code_g, action_g = goal_route
                try:
                    if action_g == "goal-enable":
                        from .goals.contract import enable_managed_goal
                        allow_lo = _strict_bool(payload, "allowLocalOnly", False)
                        raw_repos = payload.get("allowedRepos")
                        if raw_repos is not None and not isinstance(raw_repos, list):
                            raise LensApiError("invalid_allowed_repos", "allowedRepos must be a list of paths.", status_code=400)
                        res_g = enable_managed_goal(
                            code_g,
                            allow_local_only=allow_lo,
                            allowed_repos=_str_list(raw_repos) if raw_repos is not None else None,
                            soft_budget_usd=payload.get("softBudgetUsd"),
                            home_dir=store.home_dir,
                            code_root=store.code_root,
                            gemini_dir=store.gemini_dir,
                            default_repo=repo_path,
                            agent_lens_home=agent_lens_home,
                        )
                        return _json_response_no_cors(HTTPStatus.OK, res_g)
                    if action_g == "goal-bind":
                        from .goals.contract import bind_readonly_goal
                        allow_lo = _strict_bool(payload, "allowLocalOnly", False)
                        raw_p = payload.get("path")
                        if not isinstance(raw_p, str) or not raw_p.strip():
                            raise LensApiError("invalid_goal_path", "Field 'path' must be a non-empty string.", status_code=400)
                        raw_repos = payload.get("allowedRepos")
                        if raw_repos is not None and not isinstance(raw_repos, list):
                            raise LensApiError("invalid_allowed_repos", "allowedRepos must be a list of paths.", status_code=400)
                        res_g = bind_readonly_goal(
                            code_g,
                            raw_p,
                            allow_local_only=allow_lo,
                            allowed_repos=_str_list(raw_repos) if raw_repos is not None else None,
                            soft_budget_usd=payload.get("softBudgetUsd"),
                            home_dir=store.home_dir,
                            code_root=store.code_root,
                            gemini_dir=store.gemini_dir,
                            default_repo=repo_path,
                            agent_lens_home=agent_lens_home,
                        )
                        return _json_response_no_cors(HTTPStatus.OK, res_g)
                    if action_g == "goal-save":
                        from .goals.contract import save_goal_contract
                        raw_content = payload.get("content") if "content" in payload else None
                        if raw_content is not None and not isinstance(raw_content, str):
                            raise LensApiError("invalid_goal_content", "Field 'content' must be a string.", status_code=400)
                        raw_repos = payload.get("allowedRepos")
                        if raw_repos is not None and not isinstance(raw_repos, list):
                            raise LensApiError("invalid_allowed_repos", "allowedRepos must be a list of paths.", status_code=400)
                        res_g = save_goal_contract(
                            code_g,
                            content=raw_content,
                            has_soft_budget=("softBudgetUsd" in payload),
                            soft_budget_usd=payload.get("softBudgetUsd"),
                            allowed_repos=_str_list(raw_repos) if raw_repos is not None else None,
                            status=_opt_str(payload.get("status")),
                            preferred_agent=_opt_str(payload.get("preferredAgent")),
                            preferred_tier=_opt_str(payload.get("preferredTier")),
                            home_dir=store.home_dir,
                            code_root=store.code_root,
                            gemini_dir=store.gemini_dir,
                            default_repo=repo_path,
                            agent_lens_home=agent_lens_home,
                        )
                        return _json_response_no_cors(HTTPStatus.OK, res_g)
                    if action_g == "goal-unbind":
                        from .goals.contract import unbind_goal
                        res_g = unbind_goal(code_g, home_dir=store.home_dir, agent_lens_home=agent_lens_home)
                        return _json_response_no_cors(HTTPStatus.OK, res_g)
                    if action_g == "side-effects-decide":
                        from .goals.attribution import decide_side_effect
                        res_g = decide_side_effect(
                            code_g,
                            attribution_id=_opt_str(payload.get("attributionId")),
                            obs_id=_opt_str(payload.get("obsId")),
                            decision=_opt_str(payload.get("decision")),
                            alert_id=_opt_str(payload.get("alertId")),
                            alert_action=_opt_str(payload.get("alertAction")),
                            home_dir=store.home_dir,
                            agent_lens_home=agent_lens_home,
                        )
                        return _json_response_no_cors(HTTPStatus.OK, res_g)
                    return _json_response_no_cors(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "method_not_allowed"})
                except LensApiError as exc:
                    return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
            from .matter_ledger.http_api import handle_matters_post_api
            with trace_span("matters.api"):
                st, res_obj = handle_matters_post_api(path, payload, home_dir=store.home_dir, default_repo=repo_path)
            return _json_response_no_cors(st, res_obj)
        if path == "/api/workspace-artifacts":
            return _json_response_no_cors(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "method_not_allowed"})
        return _handle_manage_post(path, payload, store, skill_manager, repo_path, origin)

    if verb not in ("GET", "HEAD"):
        return _json_response(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "method_not_allowed"}, origin=origin)

    req_mock_state = _q1(query, "mockState").strip()
    if req_mock_state and not mock_only and path.startswith("/api/"):
        if is_no_cors_route:
            return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "mock_mode_disabled", "message": "Mock fixtures are only reachable when server is started with --mock-only."})
        return _json_response(HTTPStatus.FORBIDDEN, {"ok": False, "error": "mock_mode_disabled", "message": "Mock fixtures are only reachable when server is started with --mock-only."}, origin=origin)

    if path == "/api/observability/summary":
        obs = _get_obs()
        if _q1(query, "view") == "config":
            return _json_response_no_cors(HTTPStatus.OK, obs.build_config_handshake())
        return _json_response_no_cors(HTTPStatus.OK, obs.build_summary(port=server_port))

    if path == "/api/observability/export":
        obs = _get_obs()
        log_lines = _int_or(_q1(query, "logLines"), 200)
        trace_limit = _int_or(_q1(query, "traceLimit"), 50)
        telemetry_limit = _int_or(_q1(query, "telemetryLimit"), 200)
        filename, body_bytes = obs.build_export_bundle(
            port=server_port,
            log_lines=200 if log_lines is None else log_lines,
            trace_limit=50 if trace_limit is None else trace_limit,
            telemetry_limit=200 if telemetry_limit is None else telemetry_limit,
        )
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "Vary": "Origin",
            "Content-Length": str(len(body_bytes)),
        }
        return int(HTTPStatus.OK), headers, body_bytes

    if path == "/api/architecture":
        if _q1(query, "view") == "project" and not mock_only:
            from .project_inspection import project_view
            return _json_response_no_cors(HTTPStatus.OK, project_view(
                repo_path, _q1(query, "lang") == "zh-CN", _q1(query, "q").strip(),
                secret_path=_is_secret_path, impact=_q1(query, "impact") == "1",
            ))
        if mock_only or runtime_snapshot is None:
            return _json_response_no_cors(HTTPStatus.OK, {"available": False, "mockOnly": mock_only})
        return _json_response_no_cors(HTTPStatus.OK, runtime_snapshot())

    if path == "/api/health":
        return _json_response(HTTPStatus.OK, {"ok": True, "status": "ok", "mockOnly": True} if mock_only else store.get_health(), origin=origin)

    if path in ("/api/recent-work", "/api/recent-work/session"):
        if mock_only:
            return _json_response(HTTPStatus.NOT_FOUND, {"error": "offline_only"}, origin=origin)
        if not _is_localhost_host(host) or not _is_localhost_origin(origin):
            return _json_response(HTTPStatus.FORBIDDEN, {"error": "local_only"})
        sqlite_err = _get_sqlite_error()
        try:
            if path.endswith("/session"):
                if not host or (origin and urlparse(origin).netloc.lower() != host.lower()):
                    return _json_response(HTTPStatus.FORBIDDEN, {"error": "local_only"})
                from .reading_context import conversation

                result = conversation(store.home_dir, revision=_q1(query, "revision"), token=_q1(query, "ref"),
                                      sid=_q1(query, "id"), turn=int(_q1(query, "turn")))
                return _json_response(HTTPStatus.OK, result, origin=origin)
            else:
                view_mode = _q1(query, "view")
                result = _overview_singleflight(store.home_dir)
                if view_mode == "count":
                    return _json_response(HTTPStatus.OK, {"projectCount": len(result.get("projects") or [])}, origin=origin)
                if view_mode == "reading" and isinstance(result.get("evidence"), dict):
                    # Only the source page needs transcript bodies; never mutate the shared dict in place.
                    stripped_ev = {
                        k: ({rk: rv for rk, rv in row.items() if rk not in ("question", "answer")} if isinstance(row, dict) else row)
                        for k, row in result["evidence"].items()
                    }
                    out_payload = {**result, "evidence": stripped_ev}
                else:
                    out_payload = result
                encoded = json.dumps(out_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                return _json_bytes_response(HTTPStatus.OK, encoded, origin=origin)
        except (OSError, ValueError, TypeError, KeyError, sqlite_err):
            return _json_response(HTTPStatus.CONFLICT, {"error": "recent_work_unavailable"}, origin=origin)

    if path in ("/api/replay", "/api/replay/links", "/api/replay/source") and not mock_only:
        from .matter_ledger import replay as replay_mod

        sqlite_err = _get_sqlite_error()
        try:
            if path == "/api/replay/source":
                text = replay_mod.cited_source(store.home_dir, _q1(query, "hash"), int(_q1(query, "ref")))
                return _json_response(HTTPStatus.OK, {"text": text}, origin=origin)
            if path == "/api/replay/links":
                links_bytes_fn = getattr(replay_mod, "session_links_json_bytes", None)
                if callable(links_bytes_fn):
                    raw_links = links_bytes_fn(store.home_dir)
                    if isinstance(raw_links, (bytes, bytearray)):
                        return _json_bytes_response(HTTPStatus.OK, bytes(raw_links), origin=origin)
                return _json_response(HTTPStatus.OK, {"links": replay_mod.session_links(store.home_dir)}, origin=origin)
            engine_q = _q1(query, "engine")
            pub_bytes_fn = getattr(replay_mod, "published_json_bytes", None)
            if callable(pub_bytes_fn):
                raw_pub = pub_bytes_fn(store.home_dir, engine_q)
                if isinstance(raw_pub, (bytes, bytearray)):
                    return _json_bytes_response(HTTPStatus.OK, bytes(raw_pub), origin=origin)
            replay = replay_mod.published(store.home_dir, engine_q)
        except (ValueError, OSError, KeyError, sqlite_err):
            return _json_response(HTTPStatus.CONFLICT, {"error": "invalid_replay"}, origin=origin)
        return _json_response(HTTPStatus.OK, {"replay": replay}, origin=origin)

    if path == "/api/conversations/compactions":
        from .compaction_review import inspect_compactions
        params = parse_qs(urlparse(raw_path).query, keep_blank_values=True)
        ids, turns = params.get("id", []), params.get("turn", [])
        if (len(params) != 2 or len(ids) != 1 or not is_valid_session_id(ids[0]) or len(turns) != 1
                or not 0 < len(turns[0]) <= 5 or not turns[0].isascii() or not turns[0].isdecimal()
                or turns[0].startswith("0") or int(turns[0]) > 20_000):
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"error": "invalid_turn"})
        detail = None if mock_only else inspect_compactions(store.home_dir, ids[0], int(turns[0]))
        if detail is None:
            return _json_response_no_cors(HTTPStatus.NOT_FOUND, {"error": "compactions_unavailable"})
        return _json_response_no_cors(HTTPStatus.OK, {"id": ids[0], **detail})

    if path == "/api/conversations":
        if mock_only:
            from .mock_fixtures import get_mock_conversations_payload
            result = get_mock_conversations_payload(
                query=_q1(query, "q"),
                app=_q1(query, "app"),
                system=_q1(query, "system") == "1",
                offset=_int_or(_q1(query, "offset"), 0) or 0,
                sid=_q1(query, "id"),
                turn=_int_or(_q1(query, "turn"), 1) or 1,
            )
            return _json_response(HTTPStatus.OK, result, origin=origin)
        from .session_archive import browse
        turn = _q1(query, "turn")
        view = _q1(query, "view") if _q1(query, "id") else ""
        if view not in ("review", "turn"):
            view = ""
        with trace_span("conversations.browse"):
            result = browse(store.home_dir, query=_q1(query, "q"), app=_q1(query, "app"),
                            system=_q1(query, "system") == "1", offset=_int_or(_q1(query, "offset"), 0) or 0,
                            sid=_q1(query, "id"), turn=None if turn == "latest" else (_int_or(turn, 1) or 1),
                            view=view)
        if "reviewTurns" in result:
            from .session_review import indexed_usage
            from .turn_recaps import hydrate
            hydrate(store.home_dir, result)
            result["usage"] = indexed_usage(store.home_dir, agent_lens_home, result["item"])
            return _json_response_no_cors(HTTPStatus.OK, result)
        if is_no_cors_route:
            return _json_response_no_cors(HTTPStatus.OK, result)
        return _json_response(HTTPStatus.OK, result, origin=origin)

    if path == "/api/intake" or path.startswith("/api/intake/"):
        if mock_only:
            from .mock_fixtures import get_mock_intake_payload
            st_i, body_i = get_mock_intake_payload(path, query, mock_state=req_mock_state or None)
            return _json_response_no_cors(st_i, body_i)
        from .intake.http_api import handle_intake_get
        st_i, body_i = handle_intake_get(
            path,
            query,
            home_dir=store.home_dir,
            code_root=store.code_root,
            gemini_dir=store.gemini_dir,
            repo_path=repo_path,
            agent_lens_home=agent_lens_home,
            host=host or f"{DEFAULT_HOST}:{DEFAULT_PORT}",
        )
        return _json_response_no_cors(st_i, body_i)

    if path == "/api/matters" or path.startswith("/api/matters/"):
        inc_resolved = _q1(query, "includeResolved", "1").strip().lower() not in ("0", "false", "no")
        if path == "/api/matters":
            if mock_only:
                from .mock_fixtures import get_mock_matters_payload
                try:
                    return _json_response(HTTPStatus.OK, get_mock_matters_payload(req_mock_state or None, include_resolved=inc_resolved), origin=origin)
                except LensApiError as exc:
                    return _api_error_response(exc, origin=origin)
            from .matter_ledger.http_api import list_matters_api_payload
            with trace_span("matters.api"):
                matters_payload = list_matters_api_payload(home_dir=store.home_dir, include_resolved=inc_resolved)
            return _json_response(HTTPStatus.OK, matters_payload, origin=origin)
        if path == "/api/matters/learning":
            code = _q1(query, "code").strip()
            if mock_only:
                return _json_response_no_cors(HTTPStatus.OK, {"ok": True, "items": {}, "methods": [], "history": []})
            from .matter_ledger.http_api import _open_store_and_policy
            from .matter_ledger.learning import learning_snapshot
            try:
                _, _, path_db = _open_store_and_policy(store.home_dir)
                return _json_response_no_cors(HTTPStatus.OK, learning_snapshot(path_db, code))
            except _get_sqlite_error():
                return _json_response_no_cors(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "learning_read_failed"})
        if path == "/api/matters/playbooks":
            if mock_only:
                from .matter_ledger.playbooks import BUILTIN_PLAYBOOKS
                return _json_response(
                    HTTPStatus.OK,
                    {"ok": True, "mockState": req_mock_state or "default", "playbooksDir": "", "playbooks": list(BUILTIN_PLAYBOOKS)},
                    origin=origin,
                )
            from .matter_ledger.http_api import list_matter_playbooks_api_payload
            return _json_response(
                HTTPStatus.OK,
                list_matter_playbooks_api_payload(home_dir=store.home_dir, repo_path=repo_path),
                origin=origin,
            )
        if path == "/api/matters/discover":
            q_str = _q1(query, "q").strip()
            code_str = _q1(query, "code").strip() or None
            if mock_only:
                from .mock_fixtures import get_mock_matters_discover_payload
                try:
                    return _json_response(HTTPStatus.OK, get_mock_matters_discover_payload(q_str, req_mock_state or None), origin=origin)
                except LensApiError as exc:
                    return _api_error_response(exc, origin=origin)
            from .matter_ledger.http_api import discover_matters_api_payload
            return _json_response(HTTPStatus.OK, discover_matters_api_payload(q_str, matter_code=code_str, home_dir=store.home_dir), origin=origin)
        goal_route = _parse_matter_goal_route(path)
        if goal_route is not None:
            code_g, action_g = goal_route
            if action_g == "goal":
                if mock_only:
                    from .mock_fixtures import get_mock_matter_goal_payload
                    try:
                        st_g, body_g = get_mock_matter_goal_payload(code_g, req_mock_state or None)
                        return _json_response_no_cors(st_g, body_g)
                    except LensApiError as exc:
                        return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
                from .goals.contract import get_matter_goal_payload
                try:
                    res_g = get_matter_goal_payload(
                        code_g,
                        home_dir=store.home_dir,
                        agent_lens_home=agent_lens_home,
                        agent=_q1(query, "agent").strip() or None,
                        tier=_q1(query, "tier").strip() or None,
                        inline=_q1(query, "inline", "0").strip().lower() in ("1", "true", "yes"),
                        allow_local_only=_q1(query, "allowLocalOnly", "0").strip().lower() in ("1", "true", "yes"),
                    )
                    return _json_response_no_cors(HTTPStatus.OK, res_g)
                except LensApiError as exc:
                    return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
            if action_g == "side-effects":
                if mock_only:
                    from .mock_fixtures import get_mock_matter_side_effects_payload
                    try:
                        st_s, body_s = get_mock_matter_side_effects_payload(code_g, req_mock_state or None)
                        return _json_response_no_cors(st_s, body_s)
                    except LensApiError as exc:
                        return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
                from .goals.attribution import build_goal_effects_projection
                try:
                    res_s = build_goal_effects_projection(
                        code_g,
                        home_dir=store.home_dir,
                        agent_lens_home=agent_lens_home,
                    )
                    return _json_response_no_cors(HTTPStatus.OK, res_s)
                except LensApiError as exc:
                    return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
            return _json_response_no_cors(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "method_not_allowed"})
        code_seg = _sub_id(path, "/api/matters/")
        if not code_seg or "/" in code_seg:
            return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown_api_endpoint"}, origin=origin)
        if mock_only:
            from .mock_fixtures import get_mock_matter_detail_payload
            try:
                st_m, body_m = get_mock_matter_detail_payload(code_seg, req_mock_state or None)
                return _json_response(st_m, body_m, origin=origin)
            except LensApiError as exc:
                return _api_error_response(exc, origin=origin)
        from .matter_ledger.http_api import get_matter_detail_api_payload
        with trace_span("matters.api"):
            st_d, body_d = get_matter_detail_api_payload(code_seg, home_dir=store.home_dir)
        return _json_response(st_d, body_d, origin=origin)

    if path == "/api/answers/session":
        from .session_answers import ReviewBusy, session_projection
        ids = parse_qs(urlparse(raw_path).query, keep_blank_values=True).get("id", [])
        if len(ids) != 1 or not is_valid_session_id(ids[0]):
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_session_id"})
        review = _q1(query, "view") == "review"
        records = _q1(query, "records") if review else ""
        if records and records != "summary" and not (
            len(records) <= 9 and records.isascii() and records.isdecimal() and not records.startswith("0")
        ):
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_turn"})
        try:
            detail = session_projection(
                store, ids[0], repo_path, agent_lens_home, (req_mock_state or "") if mock_only else None,
                review=review, records=records,
            )
        except ReviewBusy:
            return _json_response_no_cors(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "review_busy"})
        if detail is None:
            return _json_response_no_cors(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found"})
        return _json_response_no_cors(HTTPStatus.OK, detail)

    if path == "/api/activity/failures":
        from .activity_failures import review_failures
        params = parse_qs(urlparse(raw_path).query, keep_blank_values=True)
        ids = params.get("id", [])
        if len(params) != 1 or len(ids) != 1 or not is_valid_session_id(ids[0]):
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"error": "invalid_session_id"})
        review = None if mock_only else review_failures(store, ids[0])
        if review is None:
            return _json_response_no_cors(HTTPStatus.NOT_FOUND, {"error": "activity_unavailable"})
        return _json_response_no_cors(HTTPStatus.OK, review)

    if path == "/api/activity/preview" and not mock_only:
        from .activity import recent_exchange
        return _json_response(HTTPStatus.OK, {"preview": recent_exchange(store, _q1(query, "id"))}, origin=origin)

    if path == "/api/activity" and not mock_only:
        from .activity import recent_sessions
        feed = recent_sessions(store)
        if _q1(query, "view") == "picker":
            # The chooser needs labels and issue counts, not all tool traces.
            sessions = []
            for row in feed["sessions"]:
                activity = row.get("activity") or {}
                sessions.append({
                    **{key: row.get(key) for key in ("id", "title", "sourceApp", "workspaceLabel", "lastModifiedIso")},
                    "activity": {key: activity[key] for key in ("state", "failures") if key in activity},
                })
            feed = {"sessions": sessions}
        return _json_response(HTTPStatus.OK, feed, origin=origin)

    if path == "/api/usage":
        if mock_only:
            from .mock_fixtures import get_mock_usage_payload
            try:
                return _json_response_no_cors(
                    HTTPStatus.OK,
                    get_mock_usage_payload(
                        req_mock_state or "ready_race",
                        range_key=_q1(query, "range", "7d"),
                        agent=_q1(query, "agent"),
                    ),
                )
            except LensApiError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        from .usage_stats import get_usage_dashboard
        with trace_span("usage.dashboard"):
            usage_payload = get_usage_dashboard(
                store.home_dir,
                agent_lens_home=agent_lens_home,
                range_key=_q1(query, "range", "7d"),
                start_date=_q1(query, "start"),
                end_date=_q1(query, "end"),
                agent=_q1(query, "agent"),
                model=_q1(query, "model"),
                workspace=_q1(query, "workspace"),
                limit=_int_or(_q1(query, "limit"), 50) or 50,
                offset=_int_or(_q1(query, "offset"), 0) or 0,
                force_refresh=_q1(query, "refresh", "0").strip().lower() in ("1", "true", "yes"),
            )
        return _json_response_no_cors(HTTPStatus.OK, usage_payload)

    if path == "/api/usage/day":
        start_d = _q1(query, "date") or _q1(query, "start")
        end_d = _q1(query, "endDate") or _q1(query, "end")
        if mock_only:
            from .mock_fixtures import get_mock_usage_day_payload
            try:
                return _json_response_no_cors(
                    HTTPStatus.OK,
                    get_mock_usage_day_payload(start_d or "2026-12-25", end_d, req_mock_state or "ready_race"),
                )
            except LensApiError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        from .usage_stats import get_usage_day_drilldown
        res_day = get_usage_day_drilldown(
            store.home_dir,
            agent_lens_home=agent_lens_home,
            start_date=start_d,
            end_date=end_d,
            agent=_q1(query, "agent"),
            model=_q1(query, "model"),
            workspace=_q1(query, "workspace"),
        )
        return _json_response_no_cors(HTTPStatus.OK if res_day.get("ok") else HTTPStatus.BAD_REQUEST, res_day)

    if path == "/api/usage/summary":
        if mock_only:
            from .mock_fixtures import get_mock_usage_summary_payload
            try:
                return _json_response_no_cors(
                    HTTPStatus.OK,
                    get_mock_usage_summary_payload(req_mock_state or "ready_race"),
                )
            except LensApiError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        from .usage_stats import get_usage_summary
        summary = get_usage_summary(
            store.home_dir,
            agent_lens_home=agent_lens_home,
            force_refresh=_q1(query, "refresh", "0").strip().lower() in ("1", "true", "yes"),
        )
        if _q1(query, "view") == "preview":
            summary = {
                "currency": summary["currency"], "exchangeRates": summary["exchangeRates"],
                **{period: {k: summary[period][k] for k in ("totalCostUsd", "totalRequests")}
                   for period in ("today", "last7d", "last30d")},
            }
        return _json_response_no_cors(HTTPStatus.OK, summary)

    if path == "/api/checkup":
        if _q1(query, "view") == "bound-history":
            # Only the checkout that started this listener. Never accept a path from the client.
            if mock_only or req_mock_state or repo_path is None or not (repo_path / ".git").exists():
                return _json_response_no_cors(HTTPStatus.NOT_FOUND, {"ok": False, "error": "no_bound_git_repo"})
            from .checkup.regressions import scan_regressions
            review = scan_regressions(store.home_dir, [{"fullPath": str(repo_path)}])
            return _json_response_no_cors(HTTPStatus.OK, {"ok": True, "regressionReview": review})
        if mock_only:
            from .mock_fixtures import get_mock_checkup_payload
            checkup = get_mock_checkup_payload(req_mock_state or None)
        else:
            from .checkup.engine import load_checkup_view
            with trace_span("checkup.view"):
                checkup = load_checkup_view(agent_lens_home=agent_lens_home)
        from .checkup.projections import checkup_response
        checkup = checkup_response(checkup, _q1(query, "view"), None if mock_only else store.home_dir)
        return _json_response_no_cors(HTTPStatus.OK, checkup)

    if path == "/api/attention/ignore":
        return _json_response_no_cors(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "method_not_allowed"})
    if path == "/api/attention":
        view = _q1(query, "view")
        if view in ("turn", "cleared"):
            # parse_qs ordinarily drops blank values. An incomplete history
            # link must not silently become a normal request for this turn.
            query = parse_qs(urlparse(raw_path).query, keep_blank_values=True)
            if any(len(values) != 1 for key, values in query.items()
                   if key in ("view", "attention", "id", "turn", "clearing")):
                empty = {"ok": True, "requests": []} if view == "cleared" else {"ready": True, "item": None}
                return _json_response_no_cors(HTTPStatus.OK, empty)
        if view == "cleared" or (view == "turn" and "clearing" in query):
            if mock_only:
                empty = {"ok": True, "requests": []} if view == "cleared" else {"ready": True, "item": None}
                return _json_response_no_cors(HTTPStatus.OK, empty)
            from .attention import recent_clearances_projection
            sid, key = _q1(query, "id"), _q1(query, "attention")
            turn = _int_or(_q1(query, "turn"), 0) or 0
            targeted = view == "turn" or any(k in query for k in ("attention", "id", "turn", "clearing"))
            recent = recent_clearances_projection(
                store, agent_lens_home=agent_lens_home,
                target=(key, sid, turn, _q1(query, "clearing")) if targeted else None,
                on_new_clearance=on_new_clearance,
            )
            if view == "cleared":
                return _json_response_no_cors(HTTPStatus.OK, recent)
            from .intervention import intervention_thread
            return _json_response_no_cors(
                HTTPStatus.OK, intervention_thread(store.home_dir, recent, sid, turn, key),
            )
        if view == "ignored" and not mock_only:
            from .attention import ignored_requests_projection
            return _json_response_no_cors(
                HTTPStatus.OK, ignored_requests_projection(
                    store, agent_lens_home=agent_lens_home, on_new_clearance=on_new_clearance,
                ),
            )
        if mock_only:
            from .mock_fixtures import get_mock_attention_payload
            try:
                projection = get_mock_attention_payload(req_mock_state or "ready_race")
            except LensApiError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        else:
            from .attention import build_attention_projection
            with trace_span("attention.projection"):
                projection = build_attention_projection(
                    store, agent_lens_home=agent_lens_home, on_new_clearance=on_new_clearance,
                )
        if view == "ignored":
            return _json_response_no_cors(HTTPStatus.OK, {"ok": True, "requests": []})
        if view in ("menu", "turn"):
            from .intervention import intervention_thread, menu_projection
            projection = menu_projection(projection, for_thread=view == "turn", include_risk=view == "menu")
            if view == "turn":
                sid, key = _q1(query, "id"), _q1(query, "attention")
                turn = _int_or(_q1(query, "turn"), 0) or 0
                if mock_only:
                    projection = {"ready": True, "item": None}
                else:
                    projection = intervention_thread(store.home_dir, projection, sid, turn, key)
        return _json_response_no_cors(HTTPStatus.OK, projection)

    if path == "/api/postmortem/draft":
        kind = _q1(query, "kind", "session").strip().lower()
        target_id = _q1(query, "id").strip()
        if not target_id:
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing_id"})
        if kind != "session":
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_postmortem_kind"})
        if not is_valid_session_id(target_id):
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_session_id"})
        if mock_only:
            from .mock_fixtures import get_mock_postmortem_draft_payload
            try:
                return _json_response_no_cors(HTTPStatus.OK, get_mock_postmortem_draft_payload(kind, target_id))
            except LensApiError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        from .postmortem import build_session_postmortem_draft
        detail = store.get_session_detail(target_id, repo_path=repo_path, agent_lens_home=agent_lens_home, _no_copy=True)
        if detail is None:
            return _json_response_no_cors(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found"})
        return _json_response_no_cors(HTTPStatus.OK, build_session_postmortem_draft(detail))

    if path == "/api/observer/status":
        if _q1(query, "view") == "health":
            if mock_only:
                return _json_response_no_cors(HTTPStatus.OK, {"ok": False, "error": "mock_only", "agents": []})
            from .observer_health import observer_health
            return _json_response_no_cors(
                HTTPStatus.OK, observer_health(store.home_dir, agent_lens_home=agent_lens_home),
            )
        if mock_only:
            from .mock_fixtures import get_mock_observer_status_payload
            return _json_response_no_cors(HTTPStatus.OK, get_mock_observer_status_payload())
        from .observer_config import get_observer_status
        return _json_response_no_cors(HTTPStatus.OK, get_observer_status(store.home_dir, agent_lens_home=agent_lens_home))

    if path == "/api/bridge/capabilities":
        if mock_only:
            from .mock_fixtures import get_mock_bridge_capabilities_payload
            return _json_response_no_cors(HTTPStatus.OK, get_mock_bridge_capabilities_payload())
        from .bridge import probe_bridge_capabilities
        return _json_response_no_cors(HTTPStatus.OK, probe_bridge_capabilities(include_panes=_q1(query, "panes", "1") != "0"))

    if path == "/api/bridge/snapshot":
        if mock_only:
            from .mock_fixtures import get_mock_bridge_snapshot_payload
            return _json_response_no_cors(HTTPStatus.OK, get_mock_bridge_snapshot_payload(_q1(query, "paneId") or "%1"))
        from .bridge import capture_tmux_snapshot
        st, body_obj = capture_tmux_snapshot(
            pane_id=_q1(query, "paneId").strip(),
            cwd=_q1(query, "cwd").strip(),
            lines=_int_or(_q1(query, "lines"), 80) or 80,
        )
        return _json_response_no_cors(st, body_obj)

    if path == "/api/snapshot":
        raw_limit = _q1(query, "limit")
        inc_sys = _q1(query, "includeSystem", "0").strip().lower() in ("1", "true", "yes")
        if mock_only:
            from .mock_fixtures import get_mock_snapshot_payload
            try:
                return _json_response(HTTPStatus.OK, get_mock_snapshot_payload(req_mock_state or None, limit=_int_or(raw_limit, None), include_system=inc_sys), origin=origin)
            except LensApiError as exc:
                return _api_error_response(exc, origin=origin)
        cfg = load_settings(home_dir=store.home_dir)
        with trace_span("sessions.snapshot"):
            snap_payload = store.get_snapshot(
                limit=_int_or(raw_limit, cfg.snapshot_sessions) or cfg.snapshot_sessions,
                include_system=inc_sys, repo_path=repo_path, agent_lens_home=agent_lens_home,
                worktree_filter=_q1(query, "worktree").strip() or None,
                session_filter=_q1(query, "session").strip() or None, _no_copy=True,
            )
        return _json_response(HTTPStatus.OK, snap_payload, origin=origin)

    if path == "/api/manage/inventory":
        if mock_only:
            from .mock_fixtures import get_mock_manage_inventory_payload
            return _json_response(HTTPStatus.OK, get_mock_manage_inventory_payload(), origin=origin)
        manager, workspaces, base_inv = _get_manage_base_context(store, skill_manager, repo_path)
        if _q1(query, "usage") == "0":
            return _json_response(HTTPStatus.OK, manager.attach_usage_telemetry(
                base_inv, None, _no_copy=True, default_repo_path=repo_path,
            ), origin=origin)
        known_slugs = [str(sk.get("slug") or "") for sk in (base_inv.get("skills") or ()) if sk.get("slug")]
        mcp_aliases: Dict[str, str] = {}
        for m in base_inv.get("mcpServers") or ():
            if not isinstance(m, dict):
                continue
            canon = str(m.get("name") or m.get("title") or "").replace("MCP · ", "").strip().lower()
            if not canon:
                continue
            p_own = str(m.get("pluginName") or "").strip().lower()
            for cand in (canon, canon.replace("-", "_"), canon.replace("_", "-"), p_own, p_own.replace("-", "_")):
                if cand:
                    mcp_aliases[cand] = canon
        with trace_span("manage.usage_telemetry"):
            usage_tel = store.get_config_usage_telemetry(workspaces, known_skill_slugs=known_slugs, mcp_server_aliases=mcp_aliases)
        return _json_response(
            HTTPStatus.OK,
            manager.attach_usage_telemetry(
                base_inv,
                usage_tel,
                _no_copy=True,
                default_repo_path=repo_path,
            ),
            origin=origin,
        )

    if path == "/api/manage/usage-telemetry":
        if mock_only:
            from .mock_fixtures import get_mock_manage_inventory_payload
            inv_m = get_mock_manage_inventory_payload()
            ut = inv_m.get("usageTelemetry") if isinstance(inv_m.get("usageTelemetry"), dict) else {}
            empty_u = {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}}
            total_m = int(ut.get("totalSessions") or 0)
            running_m = int(ut.get("runningSessions") or 0)
            return _json_response(
                HTTPStatus.OK,
                {
                    "totalSessions": total_m,
                    "runningSessions": running_m,
                    "usageTelemetry": {"totalSessions": total_m, "runningSessions": running_m},
                    "workspaces": {
                        str(w.get("id") or ""): {
                            "sessionCount": int(w.get("sessionCount") or 0),
                            "runningSessionCount": int(w.get("runningSessionCount") or 0),
                            "lastActiveIso": str(w.get("lastActiveIso") or ""),
                        }
                        for w in (inv_m.get("workspaces") or ())
                        if isinstance(w, dict) and w.get("id")
                    },
                    "skills": {
                        str(sk.get("slug") or "").lower(): sk.get("usage") or dict(empty_u)
                        for sk in (inv_m.get("skills") or ())
                        if isinstance(sk, dict) and sk.get("slug")
                    },
                    "skillsById": {
                        str(sk.get("id") or ""): sk.get("usage") or dict(empty_u)
                        for sk in (inv_m.get("skills") or ())
                        if isinstance(sk, dict) and sk.get("id")
                    },
                    "mcp": {
                        str(m.get("name") or m.get("title") or "").replace("MCP · ", "").strip().lower(): m.get("usage") or dict(empty_u)
                        for m in (inv_m.get("mcpServers") or ())
                        if isinstance(m, dict) and (m.get("name") or m.get("title"))
                    },
                    "mcpById": {
                        str(m.get("id") or ""): m.get("usage") or dict(empty_u)
                        for m in (inv_m.get("mcpServers") or ())
                        if isinstance(m, dict) and m.get("id")
                    },
                },
                origin=origin,
            )
        _manager, workspaces, base_inv = _get_manage_base_context(store, skill_manager, repo_path)
        delta = _extract_manage_telemetry_delta(store, workspaces, base_inv, repo_path=repo_path)
        return _json_response(HTTPStatus.OK, delta, origin=origin)

    if path == "/api/bundle/export":
        if mock_only:
            from .mock_fixtures import get_mock_bundle_export_payload
            return _json_response(HTTPStatus.OK, get_mock_bundle_export_payload(), origin=origin)
        workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir, extra_paths=_repo_extra_paths(repo_path))
        return _json_response(HTTPStatus.OK, _make_manager(store, skill_manager).export_bundle(workspaces), origin=origin)

    if path.startswith("/api/sessions/"):
        sid = _sub_id(path, "/api/sessions/")
        if not is_valid_session_id(sid):
            return _json_response(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_session_id"}, origin=origin)
        if mock_only:
            from .mock_fixtures import get_mock_session_detail_payload
            detail = get_mock_session_detail_payload(sid)
        else:
            with trace_span("sessions.detail"):
                detail = store.get_session_detail(sid, repo_path=repo_path, agent_lens_home=agent_lens_home, _no_copy=True)
        if detail is None:
            return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found"}, origin=origin)
        return _json_response(HTTPStatus.OK, detail, origin=origin)

    if path == "/api/workspace-artifacts":
        raw_ws = _q1(query, "workspace").strip()
        if mock_only:
            return _json_response_no_cors(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "mockOnly": True,
                    "present": False,
                    "workspacePath": "",
                    "artifactDir": "",
                    "manifest": None,
                    "tasks": [],
                    "handoffs": [],
                    "evidence": [],
                    "correlation": {
                        "ok": True,
                        "linked": [],
                        "observed": [],
                        "candidates": [],
                        "byTask": {},
                        "summary": {
                            "linkedCount": 0,
                            "observedCount": 0,
                            "attributedCount": 0,
                            "candidateCount": 0,
                            "byProvider": {},
                            "candidateByProvider": {},
                        },
                    },
                    "diagnostics": {
                        "malformedLines": 0,
                        "malformedDetails": [],
                        "malformedEvidence": [],
                        "symlinkRejections": [],
                        "secretPathRejections": [],
                        "tamperedEvidenceCount": 0,
                        "untrustedProducerCount": 0,
                        "errors": [],
                        "warnings": [],
                    },
                },
            )
        if not raw_ws or "\x00" in raw_ws:
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_workspace_path"})
        if not raw_ws.startswith("/"):
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "absolute_path_required"})
        if _is_secret_path(pathlib.Path(raw_ws)):
            return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "secret_path_blocked"})
        try:
            real_ws = os.path.realpath(raw_ws)
            real_ws_path = pathlib.Path(real_ws)
        except OSError:
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "unresolvable_workspace_path"})
        if _is_secret_path(real_ws_path):
            return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "secret_path_blocked"})
        allowed_roots = _allowed_preview_roots(store, skill_manager, repo_path, agent_lens_home)
        if not any(_is_within_root(real_ws, r) for r in allowed_roots):
            return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "workspace_outside_allowlist"})
        try:
            if not real_ws_path.is_dir():
                return _json_response_no_cors(HTTPStatus.NOT_FOUND, {"ok": False, "error": "workspace_not_found"})
        except OSError:
            return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "permission_denied"})
        from .workspace_artifacts import build_workspace_artifacts_snapshot
        snap = build_workspace_artifacts_snapshot(
            real_ws_path,
            home_dir=store.home_dir,
            gemini_dir=store.gemini_dir,
        )
        return _json_response_no_cors(HTTPStatus.OK, snap)

    if path == "/api/preview":
        target_path = _q1(query, "path")
        raw_lines = _q1(query, "lines")
        start_line = max(1, _int_or(_q1(query, "startLine") or _q1(query, "offset"), 1) or 1)
        if mock_only:
            from .mock_fixtures import get_mock_preview_payload
            st, body_obj = get_mock_preview_payload(target_path, max_lines=_int_or(raw_lines, 100) or 100, start_line=start_line)
        else:
            cfg = load_settings(home_dir=store.home_dir)
            st, body_obj = preview_file(target_path, store, max_lines=_int_or(raw_lines, cfg.preview_lines), skill_manager=skill_manager, repo_path=repo_path, agent_lens_home=agent_lens_home, start_line=start_line)
        return _json_response(st, body_obj, origin=origin)

    if path.startswith("/api/"):
        return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown_api_endpoint"}, origin=origin)
    return _static_response(path, static_dir=static_dir, origin=origin, query=query)


_SKILL_MANAGER_PREFIXES = (
    "/api/manage/",
    "/api/skills/",
    "/api/hooks/",
    "/api/rules/",
    "/api/health/fix",
    "/api/bundle/",
    "/api/preview",
    "/api/workspace-artifacts",
)


def _needs_skill_manager(req_path: str) -> bool:
    return any(req_path.startswith(p) for p in _SKILL_MANAGER_PREFIXES)


class _HTTPHeaders:
    """Lightweight case-insensitive HTTP header container."""

    __slots__ = ("_map",)

    def __init__(self, pairs: Sequence[Tuple[str, str]] = ()) -> None:
        self._map: Dict[str, str] = {}
        for k, v in pairs:
            lk = k.lower()
            if lk in self._map:
                self._map[lk] = f"{self._map[lk]}, {v}"
            else:
                self._map[lk] = v

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        return self._map.get(key.lower(), default)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key.lower() in self._map


def _retire_closed_ignores(home: pathlib.Path, agent_lens_home: Optional[pathlib.Path]) -> None:
    try:
        from .attention_ignores import retire_closed_ignores
        retire_closed_ignores(home, agent_lens_home)
    except Exception as exc:
        _get_logger().debug("Request maintenance deferred: %s", type(exc).__name__)


class LensHTTPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(
        self, server_address: Tuple[str, int], store: SessionStore,
        static_dir: Optional[pathlib.Path] = None, skill_manager: Optional[SkillManager] = None,
        repo_path: Optional[pathlib.Path] = None, mock_only: bool = False,
        agent_lens_home: Optional[pathlib.Path] = None,
        observability: Optional[ObservabilityRuntime] = None,
        obs_cli_overrides: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.store, self.static_dir, self.skill_manager = store, static_dir, skill_manager
        self.repo_path, self.mock_only, self.agent_lens_home = repo_path, mock_only, agent_lens_home
        self.local_client_token = os.environ.get("BACKREAD_LOCAL_TOKEN", "").strip() or os.urandom(24).hex()
        self._init_lock = threading.Lock()
        from .runtime_map import RuntimeMap
        self._runtime_map = RuntimeMap()
        if mock_only and observability is not None and not observability.mock_only:
            raise ValueError("Cannot attach a non-mock ObservabilityRuntime to a mock_only LensHTTPServer.")
        self.observability = observability or create_observability_runtime(
            home_dir=store.home_dir,
            agent_lens_home=agent_lens_home,
            mock_only=mock_only,
            cli_overrides=obs_cli_overrides,
            attach_logger=not mock_only,
        )
        self._maintenance_worker: Optional[threading.Thread] = None
        self._activity_lock = threading.Lock()
        self._had_real_api_request = False
        self._active_api_requests = 0
        self.on_new_clearance: Optional[Callable[[], None]] = None
        super().__init__(server_address, LensRequestHandler)
        self.server_name = str(self.server_address[0])
        self.server_port = int(self.server_address[1])

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if getattr(self, "observability", None) is not None:
                self.observability.close()

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        if self.mock_only:
            return super().serve_forever(poll_interval)

        # The service owns the journal, independently of the menu or any
        # browser tab. A new result can wake it early. The reader never
        # submits input to persist: the worker verifies the sources itself.
        wake, stop = threading.Event(), threading.Event()
        lock = threading.Lock()
        next_scan = threading.Event()

        def request_scan() -> None:
            with lock:
                completed = next_scan
                wake.set()
            completed.wait(5.0)

        def maintain() -> None:
            from .clearance_history import maintenance_delay
            nonlocal next_scan
            while not stop.is_set():
                with lock:
                    completed, next_scan = next_scan, threading.Event()
                    wake.clear()
                _retire_closed_ignores(self.store.home_dir, self.agent_lens_home)
                completed.set()
                wake.wait(maintenance_delay(self.agent_lens_home))

        worker = threading.Thread(target=maintain, name="backread-request-maintenance", daemon=True)
        self.on_new_clearance = request_scan
        self._maintenance_worker = worker
        worker.start()
        try:
            super().serve_forever(poll_interval)
        finally:
            self.on_new_clearance = None
            stop.set()
            wake.set()
            next_scan.set()
            worker.join(timeout=2)

    def _runtime_snapshot(self) -> dict:
        with self._activity_lock:
            worker = self._maintenance_worker
            return self._runtime_map.snapshot(self.server_port, worker.is_alive() if worker else None)

    def _begin_api_request(self, path: str):
        with self._activity_lock:
            self._had_real_api_request = True
            self._active_api_requests += 1
            return self._runtime_map.begin(path)

    def _end_api_request(self, ticket, status: int) -> None:
        with self._activity_lock:
            self._runtime_map.end(ticket, status)
            if self._active_api_requests > 0:
                self._active_api_requests -= 1

    def _has_active_api_requests(self) -> bool:
        with self._activity_lock:
            return self._active_api_requests > 0

    def get_skill_manager(self) -> Any:
        if self.skill_manager is None:
            with self._init_lock:
                if self.skill_manager is None:
                    self.skill_manager = _make_manager(self.store, None)
        return self.skill_manager

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout)):
            return
        safe_msg = sanitize_observability_text(str(exc), home_dir=self.store.home_dir, max_len=256) if exc is not None else ""
        _get_logger().debug("Server connection error: %s: %s", type(exc).__name__ if exc is not None else "Unknown", safe_msg)


class LensRequestHandler(socketserver.StreamRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15.0
    rbufsize = 65536
    wbufsize = 0
    server: LensHTTPServer

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(self.timeout)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            self.disable_nagle_algorithm = True
        self.command = ""
        self.path = "/"
        self.request_version = "HTTP/1.1"
        self.headers = _HTTPHeaders()
        self.close_connection = True

    def _send_raw_response(self, status: int, headers: Mapping[str, str], body: bytes, *, send_body: bool = True) -> None:
        phrase = _STATUS_PHRASES.get(int(status), "OK")
        lines = [f"HTTP/1.1 {int(status)} {phrase}\r\n"]
        has_conn = False
        has_cl = False
        for k, v in headers.items():
            kl = k.lower()
            if kl == "connection":
                has_conn = True
            elif kl == "content-length":
                has_cl = True
            lines.append(f"{k}: {v}\r\n")
        if not has_cl and int(status) not in (204, 304):
            lines.append(f"Content-Length: {len(body)}\r\n")
        if not has_conn:
            lines.append("Connection: close\r\n" if self.close_connection else "Connection: keep-alive\r\n")
        lines.append("\r\n")
        head_bytes = "".join(lines).encode("latin-1")
        if send_body and body and int(status) not in (204, 304):
            self.connection.sendall(head_bytes + body)
        else:
            self.connection.sendall(head_bytes)

    def _read_chunked_body(self, max_bytes: int) -> Tuple[bytes, bool]:
        chunks: List[bytes] = []
        total = 0
        too_large = False
        while True:
            size_line = self.rfile.readline(1024)
            if not size_line:
                self.close_connection = True
                break
            raw_size = size_line.split(b";", 1)[0].strip()
            try:
                chunk_len = int(raw_size, 16)
            except ValueError:
                self.close_connection = True
                return b"", False
            if chunk_len == 0:
                while True:
                    trailer = self.rfile.readline(8192)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            if total + chunk_len > max_bytes:
                too_large = True
                self.close_connection = True
                break
            data = self.rfile.read(chunk_len)
            if len(data) < chunk_len:
                self.close_connection = True
                break
            chunks.append(data)
            total += chunk_len
            _crlf = self.rfile.readline(4)
        return (b"" if too_large else b"".join(chunks)), too_large

    def _send_early_error(self, status: int, error_code: str, *, target: str = "") -> None:
        self.close_connection = True
        body = json.dumps({"ok": False, "error": error_code}, separators=(",", ":")).encode("utf-8")
        inbound_req_id = self.headers.get("X-Request-Id") if getattr(self, "headers", None) is not None else None
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            "X-Request-Id": parse_or_create_request_id(inbound_req_id),
            "Content-Length": str(len(body)),
            "Connection": "close",
        }
        eff_target = target or getattr(self, "path", "")
        if eff_target.startswith("/api/"):
            inbound_tp = self.headers.get("traceparent") if getattr(self, "headers", None) is not None else None
            _tid, _sid, _psid, out_tp = parse_or_create_traceparent(inbound_tp)
            headers["traceparent"] = out_tp
        self._send_raw_response(status, headers, body)

    def _handle_one_request(self) -> None:
        self.command = ""
        self.path = "/"
        self.request_version = "HTTP/1.1"
        self.headers = _HTTPHeaders()
        raw_line = self.rfile.readline(65537)
        if not raw_line:
            self.close_connection = True
            return
        if len(raw_line) > 65536:
            self._send_early_error(HTTPStatus.URI_TOO_LONG, "uri_too_long")
            return
        req_line = raw_line.decode("iso-8859-1").rstrip("\r\n")
        parts = req_line.split()
        if len(parts) == 3:
            method, target, version = parts
            if version not in ("HTTP/1.1", "HTTP/1.0"):
                self._send_early_error(HTTPStatus.BAD_REQUEST, "invalid_http_version", target=target)
                return
        elif len(parts) == 2 and parts[0] == "GET":
            method, target, version = parts[0], parts[1], "HTTP/0.9"
        else:
            self._send_early_error(HTTPStatus.BAD_REQUEST, "malformed_request_line")
            return

        hdr_pairs: List[Tuple[str, str]] = []
        if version != "HTTP/0.9":
            hdr_count = 0
            while True:
                hline = self.rfile.readline(65537)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                if len(hline) > 65536:
                    self._send_early_error(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "header_too_large", target=target)
                    return
                if hline[:1] in (b" ", b"\t"):
                    self._send_early_error(HTTPStatus.BAD_REQUEST, "obs_fold_rejected", target=target)
                    return
                hdr_count += 1
                if hdr_count > 100:
                    self._send_early_error(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "too_many_headers", target=target)
                    return
                decoded = hline.decode("iso-8859-1").rstrip("\r\n")
                if ":" not in decoded:
                    self._send_early_error(HTTPStatus.BAD_REQUEST, "malformed_header", target=target)
                    return
                k, v = decoded.split(":", 1)
                if not k or k != k.strip() or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in k):
                    self._send_early_error(HTTPStatus.BAD_REQUEST, "invalid_header_name", target=target)
                    return
                hdr_pairs.append((k, v.strip()))

        self.headers = _HTTPHeaders(hdr_pairs)
        if "transfer-encoding" in self.headers and "content-length" in self.headers:
            self._send_early_error(HTTPStatus.BAD_REQUEST, "ambiguous_body_framing", target=target)
            return

        if not target.startswith("/"):
            parsed_t = urlparse(target)
            if parsed_t.scheme.lower() in ("http", "https") and parsed_t.netloc:
                if not _is_localhost_host(parsed_t.netloc):
                    self._send_early_error(HTTPStatus.FORBIDDEN, "strict_local_origin_required", target=parsed_t.path or "/")
                    return
                norm_p = parsed_t.path or "/"
                target = f"{norm_p}?{parsed_t.query}" if parsed_t.query else norm_p
            elif not (method == "OPTIONS" and target == "*"):
                self._send_early_error(HTTPStatus.BAD_REQUEST, "invalid_request_target", target=target)
                return

        # HTTP methods are case-sensitive per RFC 9110 §9.1.
        self.command = method
        self.path = target
        self.request_version = version
        conn_hdr = (self.headers.get("connection") or "").lower()
        if version == "HTTP/1.1":
            self.close_connection = "close" in conn_hdr
        elif version == "HTTP/1.0":
            self.close_connection = "keep-alive" not in conn_hdr
        else:
            self.close_connection = True

        if self.command == "GET":
            self.do_GET()
        elif self.command == "HEAD":
            self.do_HEAD()
        elif self.command == "POST":
            self.do_POST()
        elif self.command == "OPTIONS":
            self.do_OPTIONS()
        else:
            self._send_early_error(HTTPStatus.NOT_IMPLEMENTED, "method_not_implemented", target=self.path)

    def handle(self) -> None:
        self.close_connection = False
        try:
            while not self.close_connection:
                self._handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
            return

    def _write_dispatched(
        self,
        method: str,
        body: bytes = b"",
        body_too_large: bool = False,
        *,
        send_body: bool = True,
    ) -> None:
        req_path, req_query = _split_path_query(self.path)
        is_api = req_path.startswith("/api/")
        obs = getattr(self.server, "observability", None)
        suppress_disk = bool(self.server.mock_only) or (
            req_path == "/api/observability/events" and (obs is None or not obs.telemetry_enabled)
        )
        ctx, ctx_token = begin_request_context(
            method=method,
            raw_path=self.path,
            request_id=self.headers.get("X-Request-Id"),
            traceparent=self.headers.get("traceparent"),
            suppress_disk_write=suppress_disk,
            owner_runtime=obs,
        )
        try:
            client_ip = str(self.client_address[0]) if self.client_address else ""
            origin = self.headers.get("Origin") or ""
            host = self.headers.get("Host") or ""
            accept_enc = self.headers.get("Accept-Encoding") or ""
            accept_gzip = _accepts_gzip(accept_enc)
            if_none_match = self.headers.get("If-None-Match") or ""

            if method in ("GET", "HEAD") and not is_api:
                if not _is_loopback_peer(client_ip):
                    status, headers, resp_body = _json_response_no_cors(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "non_loopback_client_forbidden"},
                    )
                else:
                    status, headers, resp_body = _static_response(
                        req_path,
                        static_dir=self.server.static_dir,
                        origin=origin,
                        query=req_query,
                        accept_gzip=accept_gzip,
                        if_none_match=if_none_match,
                    )
                total_ms = ctx.elapsed_ms()
                self._send_raw_response(status, headers, resp_body, send_body=send_body and method != "HEAD")
                if obs is not None:
                    obs.record_request(
                        ctx,
                        status=status,
                        duration_ms=total_ms,
                        bytes_out=0 if method == "HEAD" else len(resp_body),
                        resp_body=resp_body,
                        suppress_disk_logs=suppress_disk,
                    )
                return

            tracked = (
                method != "OPTIONS"
                and is_api
                and req_path not in ("/api/health", "/api/architecture", "/api/observability/summary")
            )
            ticket = self.server._begin_api_request(req_path) if tracked else None
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            try:
                eff_sm = self.server.get_skill_manager() if _needs_skill_manager(req_path) else self.server.skill_manager
                dispatch_method = "HEAD" if (method == "HEAD" and req_path in _OBSERVABILITY_ALLOWED_METHODS) else ("GET" if method == "HEAD" else method)
                status, headers, resp_body = dispatch_request(
                    method=dispatch_method, raw_path=self.path, store=self.server.store, static_dir=self.server.static_dir,
                    origin=origin, host=host, body=body,
                    skill_manager=eff_sm, body_too_large=body_too_large,
                    repo_path=self.server.repo_path, mock_only=self.server.mock_only, agent_lens_home=self.server.agent_lens_home,
                    client_address=client_ip,
                    local_token=self.headers.get("X-Backread-Local-Token") or "",
                    expected_local_token=getattr(self.server, "local_client_token", ""),
                    sec_fetch_site=self.headers.get("Sec-Fetch-Site") or "",
                    on_new_clearance=self.server.on_new_clearance,
                    runtime_snapshot=self.server._runtime_snapshot,
                    observability=obs,
                    server_port=int(getattr(self.server, "server_port", 0)),
                )
            finally:
                if ticket is not None:
                    self.server._end_api_request(ticket, status)
            out_headers = dict(headers)
            if is_api:
                ctype = out_headers.get("Content-Type", "").lower()
                if "application/json" in ctype:
                    out_headers["Cache-Control"] = "no-store"
                    if _is_loopback_peer(client_ip):
                        out_headers["Vary"] = _merge_vary("Origin", out_headers.get("Vary", ""))
                    else:
                        out_headers["Vary"] = _merge_vary("Accept-Encoding, Origin", out_headers.get("Vary", ""))
                        if send_body and method != "HEAD" and accept_gzip and len(resp_body) > 1024:
                            gz_body = _gzip_bytes(resp_body, level=1)
                            if len(gz_body) < len(resp_body):
                                resp_body = gz_body
                                out_headers["Content-Encoding"] = "gzip"
                                out_headers["Content-Length"] = str(len(gz_body))
            total_ms = ctx.elapsed_ms()
            if is_api:
                out_headers["X-Request-Id"] = ctx.request_id
                out_headers["traceparent"] = ctx.traceparent
                out_headers["Server-Timing"] = format_server_timing(total_ms, ctx.spans)
            self._send_raw_response(status, out_headers, resp_body, send_body=send_body and method != "HEAD")
            if obs is not None:
                obs.record_request(
                    ctx,
                    status=status,
                    duration_ms=total_ms,
                    bytes_out=0 if method == "HEAD" else len(resp_body),
                    resp_body=resp_body,
                    suppress_disk_logs=suppress_disk,
                )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout):
            self.close_connection = True
            return
        except Exception as exc:
            safe_route = normalize_api_route(self.path)
            safe_msg = sanitize_observability_text(str(exc), home_dir=self.server.store.home_dir, max_len=256)
            if not suppress_disk:
                _get_logger().warning("Unhandled error handling %s %s: %s: %s", method, safe_route, type(exc).__name__, safe_msg)
            self.close_connection = True
            total_ms = ctx.elapsed_ms()
            err_body = b'{"ok":false,"error":"internal_server_error"}'
            err_headers = {
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": "no-store",
                "Vary": "Origin",
                "X-Request-Id": ctx.request_id,
                "traceparent": ctx.traceparent,
                "Server-Timing": format_server_timing(total_ms, ctx.spans),
                "Content-Length": str(len(err_body)),
                "Connection": "close",
            }
            if obs is not None:
                obs.record_request(
                    ctx,
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                    duration_ms=total_ms,
                    bytes_out=0 if method == "HEAD" else len(err_body),
                    resp_body=err_body,
                    suppress_disk_logs=suppress_disk,
                    exception_type=type(exc).__name__,
                )
            try:
                self._send_raw_response(HTTPStatus.INTERNAL_SERVER_ERROR, err_headers, err_body, send_body=send_body and method != "HEAD")
            except OSError as write_exc:
                if not suppress_disk:
                    _get_logger().debug("Failed writing 500 fallback response: %s", type(write_exc).__name__)
        finally:
            end_request_context(ctx_token)

    def do_OPTIONS(self) -> None:
        self._write_dispatched("OPTIONS")

    def do_GET(self) -> None:
        self._write_dispatched("GET")

    def do_HEAD(self) -> None:
        self._write_dispatched("HEAD", send_body=False)

    def do_POST(self) -> None:
        req_path, _ = _split_path_query(self.path)
        max_bytes = _max_post_body_bytes(req_path)
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            if (self.headers.get("Expect") or "").lower() == "100-continue":
                self.connection.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            body, too_large = self._read_chunked_body(max_bytes)
            self._write_dispatched("POST", body=body, body_too_large=too_large)
            return
        raw_cl = (self.headers.get("Content-Length") or "").strip()
        if raw_cl:
            parsed_cl = _int_or(raw_cl, None)
            if parsed_cl is None or parsed_cl < 0:
                self._send_early_error(HTTPStatus.BAD_REQUEST, "invalid_content_length")
                return
            length = parsed_cl
        else:
            length = 0
        if length > max_bytes:
            self.close_connection = True
            self._write_dispatched("POST", body_too_large=True)
            return
        if (self.headers.get("Expect") or "").lower() == "100-continue":
            self.connection.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        self._write_dispatched("POST", body=self.rfile.read(length) if length > 0 else b"")


def create_server(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, static_dir: Optional[pathlib.Path] = DEFAULT_STATIC_DIR,
    store: Optional[SessionStore] = None, skill_manager: Optional[SkillManager] = None,
    repo_path: Optional[pathlib.Path] = None, mock_only: bool = False, agent_lens_home: Optional[pathlib.Path] = None,
    observability: Optional[ObservabilityRuntime] = None,
    obs_cli_overrides: Optional[Mapping[str, Any]] = None,
) -> LensHTTPServer:
    if store is None:
        from .session_store import SessionStore as _SessionStore

        eff_store: Any = _SessionStore()
    else:
        eff_store = store
    return LensHTTPServer(
        (host, port),
        store=eff_store,
        static_dir=static_dir,
        skill_manager=skill_manager,
        repo_path=repo_path,
        mock_only=mock_only,
        agent_lens_home=agent_lens_home,
        observability=observability,
        obs_cli_overrides=obs_cli_overrides,
    )


def _expand_home_fast(raw: Optional[str], home: pathlib.Path, fallback: str) -> pathlib.Path:
    val = (raw or "").strip() or fallback
    if val == "~":
        return home
    if val.startswith("~/"):
        return home / val[2:]
    return pathlib.Path(val).expanduser()


def _pos_int_fast(val: Any, fallback: int) -> int:
    if isinstance(val, bool) or val is None:
        return fallback
    try:
        n = int(val)
    except (TypeError, ValueError):
        return fallback
    return n if 1 <= n <= 65535 else fallback


def _fast_boot_settings(
    *,
    home_arg: Optional[str],
    host_arg: Optional[str],
    port_arg: Optional[int],
    code_root_arg: Optional[str],
) -> Tuple[pathlib.Path, str, int, pathlib.Path]:
    """Read server boot fields directly without importing lens_data.settings/dataclasses/inspect."""
    home = pathlib.Path(home_arg).expanduser() if home_arg else pathlib.Path.home()
    file_cfg: Dict[str, Any] = {}
    settings_path = home / ".config" / "agent-lens" / "settings.json"
    try:
        if settings_path.is_file():
            loaded = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                file_cfg = loaded
    except (OSError, ValueError):
        file_cfg = {}
    srv_c = file_cfg.get("server") if isinstance(file_cfg.get("server"), dict) else {}
    paths_c = file_cfg.get("paths") if isinstance(file_cfg.get("paths"), dict) else {}
    env_host = (os.environ.get("AGENT_LENS_HOST") or "").strip()
    file_host = str(srv_c.get("host") or "").strip()
    host = (host_arg or "").strip() or env_host or file_host or DEFAULT_HOST
    file_port = _pos_int_fast(srv_c.get("port"), DEFAULT_PORT)
    env_port = _pos_int_fast((os.environ.get("AGENT_LENS_PORT") or "").strip(), file_port)
    port = 0 if port_arg == 0 else (_pos_int_fast(port_arg, env_port) if port_arg is not None else env_port)
    code_root = _expand_home_fast(
        code_root_arg or (os.environ.get("AGENT_LENS_CODE_ROOT") or "").strip() or (str(paths_c.get("codeRoot") or "") if paths_c else ""),
        home,
        "~/code",
    )
    return home, host, port, code_root


def _resolve_repo_root_fast(raw_repo: Optional[str], mock_only: bool) -> Optional[pathlib.Path]:
    if raw_repo:
        if mock_only:
            return pathlib.Path(raw_repo).expanduser()
        probe = pathlib.Path(raw_repo).expanduser()
        try:
            if probe.is_dir():
                git_entry = probe / ".git"
                if git_entry.is_dir() and (git_entry / "HEAD").is_file():
                    return pathlib.Path(os.path.realpath(str(probe)))
        except OSError as exc:
            _get_logger().debug("Fast repo root probe fell back: %s", type(exc).__name__)
        return resolve_repo_root(raw_repo)
    if mock_only:
        return None
    try:
        cur = pathlib.Path.cwd()
        for cand in (cur, *cur.parents):
            git_entry = cand / ".git"
            if git_entry.is_dir() and (git_entry / "HEAD").is_file():
                return pathlib.Path(os.path.realpath(str(cand)))
            if git_entry.is_file():
                break
        return resolve_repo_root(cur)
    except (LensApiError, OSError):
        return None


def _is_port_actively_listening(host: str, port: int) -> bool:
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
    try:
        with socket.create_connection((probe_host, port), timeout=0.15):
            return True
    except OSError:
        return False


def _parse_server_args(argv: Optional[Sequence[str]]) -> Dict[str, Any]:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    valid_log_levels = ("DEBUG", "INFO", "WARNING", "ERROR")
    opts: Dict[str, Any] = {
        "host": None,
        "port": None,
        "auto_port": False,
        "repo": None,
        "mock_only": False,
        "reload": False,
        "open_chrome": False,
        "no_menubar": False,
        "log_level": None,
        "no_log_file": False,
        "telemetry": None,
        "agent_lens_home": None,
        "static_dir": str(DEFAULT_STATIC_DIR),
        "home": None,
        "code_root": None,
        "store_dir": None,
        "backup_root": None,
        "agents_dir": None,
        "gemini_dir": None,
    }
    value_flags = {
        "--host": "host",
        "--port": "port",
        "--repo": "repo",
        "--log-level": "log_level",
        "--agent-lens-home": "agent_lens_home",
        "--static-dir": "static_dir",
        "--home": "home",
        "--code-root": "code_root",
        "--store-dir": "store_dir",
        "--backup-root": "backup_root",
        "--agents-dir": "agents_dir",
        "--gemini-dir": "gemini_dir",
        "--antigravity-dir": "gemini_dir",
    }
    bool_flags = {
        "--auto-port": "auto_port",
        "--mock-only": "mock_only",
        "--reload": "reload",
        "--open-chrome": "open_chrome",
        "--no-menubar": "no_menubar",
        "--no-log-file": "no_log_file",
    }
    use_argparse = False
    i = 0
    n = len(raw_argv)
    while i < n:
        tok = raw_argv[i]
        if tok in ("-h", "--help"):
            use_argparse = True
            break
        if tok == "--telemetry":
            opts["telemetry"] = True
            i += 1
            continue
        if tok == "--no-telemetry":
            opts["telemetry"] = False
            i += 1
            continue
        if tok in bool_flags:
            opts[bool_flags[tok]] = True
            i += 1
            continue
        if "=" in tok:
            flag, val = tok.split("=", 1)
            if flag in value_flags:
                dest = value_flags[flag]
                if dest == "port":
                    try:
                        opts[dest] = int(val)
                    except ValueError:
                        use_argparse = True
                        break
                elif dest == "log_level":
                    up_lvl = val.strip().upper()
                    if up_lvl not in valid_log_levels:
                        use_argparse = True
                        break
                    opts[dest] = up_lvl
                else:
                    opts[dest] = val
                i += 1
                continue
        if tok in value_flags and i + 1 < n:
            dest = value_flags[tok]
            val = raw_argv[i + 1]
            if dest == "port":
                try:
                    opts[dest] = int(val)
                except ValueError:
                    use_argparse = True
                    break
            elif dest == "log_level":
                up_lvl = val.strip().upper()
                if up_lvl not in valid_log_levels:
                    use_argparse = True
                    break
                opts[dest] = up_lvl
            else:
                opts[dest] = val
            i += 2
            continue
        use_argparse = True
        break

    if not use_argparse:
        return opts

    import argparse

    def _parse_log_level_arg(raw: str) -> str:
        up = str(raw).strip().upper()
        if up not in valid_log_levels:
            raise argparse.ArgumentTypeError(f"invalid log level: {raw!r} (choose from DEBUG, INFO, WARNING, ERROR)")
        return up

    ap = argparse.ArgumentParser(description="Backread local control plane & observability server.")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--auto-port", action="store_true", default=False)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--mock-only", action="store_true", default=False)
    ap.add_argument("--reload", action="store_true", default=False)
    ap.add_argument("--no-menubar", action="store_true", help="Skip the macOS menu bar for this launch")
    ap.add_argument("--open-chrome", action="store_true", help="Open this server in Chrome on macOS")
    ap.add_argument("--log-level", type=_parse_log_level_arg, default=None)
    ap.add_argument("--no-log-file", action="store_true", default=False)
    ap.add_argument("--telemetry", dest="telemetry", action="store_true", default=None)
    ap.add_argument("--no-telemetry", dest="telemetry", action="store_false", default=None)
    ap.add_argument("--agent-lens-home", default=None)
    ap.add_argument("--static-dir", default=str(DEFAULT_STATIC_DIR))
    ap.add_argument("--home", default=None)
    ap.add_argument("--code-root", default=None)
    ap.add_argument("--store-dir", default=None)
    ap.add_argument("--backup-root", default=None)
    ap.add_argument("--agents-dir", default=None)
    ap.add_argument("--gemini-dir", "--antigravity-dir", dest="gemini_dir", default=None)
    return vars(ap.parse_args(raw_argv))


def _start_menubar(args: Mapping[str, Any], host: str, port: int, home: pathlib.Path) -> None:
    """Only a local interactive server owns a menu bar. Never block HTTP startup."""
    if (sys.platform != "darwin" or host != "127.0.0.1" or args["mock_only"] or args["no_menubar"]
            or os.environ.get("AGENT_LENS_NO_MENUBAR") == "1"
            or any(os.environ.get(key) for key in ("CI", "SSH_CONNECTION", "AGENT_LENS_NONINTERACTIVE"))):
        return
    import pwd

    try:
        if home.resolve() != pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
            return
    except (KeyError, OSError, RuntimeError):
        return
    launcher = pathlib.Path(__file__).resolve().parents[1] / "macos/menubar.py"
    command = [sys.executable, "-B", str(launcher), "--host", host, "--port", str(port),
               "--server-pid", str(os.getpid()), "--lang", "zh-CN" if args["open_chrome"] else "en"]
    if args["open_chrome"]:
        command.append("--open-chrome")
    if args["reload"] and os.environ.get("BACKREAD_DEV_WEB_PORT"):
        command.extend(["--web-port", os.environ["BACKREAD_DEV_WEB_PORT"]])

    def launch() -> None:
        import subprocess

        try:
            subprocess.run(command, stdin=subprocess.DEVNULL, check=True, timeout=150)
        except (OSError, subprocess.SubprocessError):
            print("[backread] Menu bar unavailable. The web app is still running.", file=sys.stderr, flush=True)

    threading.Thread(target=launch, name="backread-menubar", daemon=True).start()


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_server_args(argv)
    mock_only = bool(args["mock_only"])

    if args["store_dir"] or args["backup_root"]:
        cfg = load_settings(
            home_dir=pathlib.Path(args["home"]).expanduser() if args["home"] else None,
            cli_overrides={
                "host": args["host"],
                "port": None if args["port"] == 0 else args["port"],
                "code_root": args["code_root"],
                "store_dir": args["store_dir"],
                "backup_root": args["backup_root"],
            },
        )
        home_dir, host, port, code_root = cfg.home_dir, cfg.host, (0 if args["port"] == 0 else cfg.port), cfg.code_root
        override_store_dir: Optional[pathlib.Path] = cfg.store_dir
        override_backup_root: Optional[pathlib.Path] = cfg.backup_root
    else:
        home_dir, host, port, code_root = _fast_boot_settings(
            home_arg=args["home"],
            host_arg=args["host"],
            port_arg=args["port"],
            code_root_arg=args["code_root"],
        )
        override_store_dir = None
        override_backup_root = None

    agents_p = pathlib.Path(args["agents_dir"]).expanduser() if args["agents_dir"] else (home_dir / ".agents")
    gemini_p = pathlib.Path(args["gemini_dir"]).expanduser() if args["gemini_dir"] else (home_dir / ".gemini")
    repo_p = _resolve_repo_root_fast(args["repo"], mock_only)

    store: Any = _LazySessionStore(home_dir=home_dir, code_root=code_root, global_agents_dir=agents_p, gemini_dir=gemini_p)
    manager: Any = None
    if override_store_dir is not None or override_backup_root is not None:
        from .skill_manager import SkillManager as _SkillManager

        manager = _SkillManager(
            home_dir=home_dir, code_root=code_root, global_agents_dir=agents_p, gemini_dir=gemini_p,
            store_dir=override_store_dir, backup_root=override_backup_root,
        )

    static_p = pathlib.Path(args["static_dir"]).expanduser() if args["static_dir"] else None
    alh_p = pathlib.Path(args["agent_lens_home"]).expanduser() if args["agent_lens_home"] else None
    obs_cli_overrides: Dict[str, Any] = {}
    if args.get("log_level") is not None:
        obs_cli_overrides["log_level"] = args["log_level"]
    if args.get("no_log_file"):
        obs_cli_overrides["log_to_file"] = False
    if args.get("telemetry") is not None:
        obs_cli_overrides["telemetry_enabled"] = bool(args["telemetry"])

    httpd: Optional[LensHTTPServer] = None
    if port == 0:
        httpd = create_server(
            host=host, port=0, static_dir=static_p, store=store, skill_manager=manager,
            repo_path=repo_p, mock_only=mock_only, agent_lens_home=alh_p,
            obs_cli_overrides=obs_cli_overrides,
        )
    elif args["auto_port"]:
        orig_port = port
        for cand in range(orig_port, min(orig_port + 21, 65536)):
            if _is_port_actively_listening(host, cand):
                continue
            try:
                httpd = create_server(
                    host=host, port=cand, static_dir=static_p, store=store, skill_manager=manager,
                    repo_path=repo_p, mock_only=mock_only, agent_lens_home=alh_p,
                    obs_cli_overrides=obs_cli_overrides,
                )
                if cand != orig_port:
                    print(f"[backread] Port {orig_port} is already in use; using free API port {cand} for this session", flush=True)
                break
            except PermissionError:
                sys.stderr.write("[backread] The current environment does not allow local HTTP listeners.\n")
                return 4
            except OSError:
                continue
        if httpd is None:
            sys.stderr.write(f"[backread] Error: no free API port available near {host}:{orig_port}.\n")
            return 1
    else:
        if _is_port_actively_listening(host, port):
            sys.stderr.write(
                f"[backread] Error: API port {host}:{port} is already in use. Stop the existing process or pass --port <free_port>.\n"
            )
            return 1
        try:
            httpd = create_server(
                host=host, port=port, static_dir=static_p, store=store, skill_manager=manager,
                repo_path=repo_p, mock_only=mock_only, agent_lens_home=alh_p,
                obs_cli_overrides=obs_cli_overrides,
            )
        except PermissionError:
            sys.stderr.write("[backread] The current environment does not allow local HTTP listeners.\n")
            return 4
        except OSError:
            sys.stderr.write(
                f"[backread] Error: API port {host}:{port} is already in use. Stop the existing process or pass --port <free_port>.\n"
            )
            return 1

    actual_host, actual_port = httpd.server_address[:2]
    print(f"[backread] API server listening on http://{actual_host}:{actual_port}", flush=True)
    if mock_only:
        print("[backread] mode: mock-only (in-memory read-only fixtures)", flush=True)
    elif repo_p is not None:
        print(f"[backread] bound repo: {sanitize_observability_text(str(repo_p), home_dir=home_dir, max_len=256)}", flush=True)
    if static_p and static_p.is_dir():
        print(f"[backread] serving static UI from {sanitize_observability_text(str(static_p), home_dir=home_dir, max_len=256)}", flush=True)

    shutdown_event = threading.Event()

    if not mock_only and os.environ.get("AGENT_LENS_NO_NATIVE", "").strip() != "1":
        has_native_root = bool(os.environ.get("BACKREAD_NATIVE_DIR", "").strip()) or (home_dir / ".agent-lens").is_dir()
        if has_native_root:
            def _start_native_build() -> None:
                if shutdown_event.wait(1.5):
                    return
                while httpd._has_active_api_requests():
                    if shutdown_event.wait(0.2):
                        return
                try:
                    from . import _native
                    fn = getattr(_native, "ensure_native_build_async", None)
                    if callable(fn):
                        fn(home_dir, mock_only=False)
                except ImportError as exc:
                    _get_logger().debug("Native accelerator module unavailable: %s", type(exc).__name__)
                except Exception as exc:
                    _get_logger().debug(
                        "Background native build skipped: %s: %s",
                        type(exc).__name__,
                        sanitize_observability_text(str(exc), home_dir=home_dir, max_len=160),
                    )

            threading.Thread(target=_start_native_build, name="lens-native-build", daemon=True).start()

    if not mock_only and not os.environ.get("AGENT_LENS_NO_WARMUP"):
        def _startup_warmup() -> None:
            if shutdown_event.wait(1.5):
                return
            if httpd._had_real_api_request:
                return
            try:
                try:
                    _overview_singleflight(store.home_dir)
                except Exception as exc:
                    _get_logger().debug(
                        "Startup warmup reading_context.overview skipped: %s: %s",
                        type(exc).__name__,
                        sanitize_observability_text(str(exc), home_dir=home_dir, max_len=160),
                    )
                if shutdown_event.is_set() or httpd._had_real_api_request:
                    return
                try:
                    from . import activity

                    activity.recent_sessions(store)
                except Exception as exc:
                    _get_logger().debug(
                        "Startup warmup activity.recent_sessions skipped: %s: %s",
                        type(exc).__name__,
                        sanitize_observability_text(str(exc), home_dir=home_dir, max_len=160),
                    )
            except Exception as exc:
                _get_logger().debug(
                    "Startup warmup import skipped: %s: %s",
                    type(exc).__name__,
                    sanitize_observability_text(str(exc), home_dir=home_dir, max_len=160),
                )

        threading.Thread(target=_startup_warmup, name="lens-startup-warmup", daemon=True).start()

    _start_menubar(args, actual_host, actual_port, home_dir)
    if args["open_chrome"] and actual_host == "127.0.0.1" and sys.platform == "darwin":
        import subprocess
        url = f"http://127.0.0.1:{actual_port}/?lang=zh-CN"
        # Only open the port this process owns, after a successful bind.
        try:
            subprocess.run(["/usr/bin/open", "-a", "Google Chrome", url], check=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            print(f"[backread] Open {url} in your browser.", flush=True)
    reload_triggered = [False]
    if args["reload"] and argv is None:
        pkg_dir = pathlib.Path(__file__).resolve().parent
        def _snap() -> Dict[str, int]:
            out: Dict[str, int] = {}
            for py_f in pkg_dir.rglob("*.py"):
                try:
                    out[str(py_f)] = int(py_f.stat().st_mtime_ns)
                except OSError:
                    continue
            return out
        init_mtimes = _snap()
        def _watch() -> None:
            while not reload_triggered[0] and not shutdown_event.is_set():
                if shutdown_event.wait(1.0):
                    return
                if _snap() != init_mtimes:
                    reload_triggered[0] = True
                    print("[backread] python change detected; reloading API server...", flush=True)
                    httpd.shutdown()
                    return
        threading.Thread(target=_watch, name="lens-dev-reload", daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[backread] shutting down.", flush=True)
    finally:
        shutdown_event.set()
        httpd.server_close()
    if reload_triggered[0] and argv is None:
        # Keep both the process identity and the address used by the status item.
        restart_args = sys.argv[1:]
        if args["port"] == 0 or (args["auto_port"] and actual_port != args["port"]):
            restart_args.extend(["--port", str(actual_port)])
        if not args["no_menubar"]:
            restart_args.append("--no-menubar")
        os.execv(sys.executable, [sys.executable, "-m", "lens_data.server", *restart_args])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
