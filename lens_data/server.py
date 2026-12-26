"""Stdlib local HTTP API & static file server for Backread (default 127.0.0.1:4318)."""

from __future__ import annotations

import argparse
import fnmatch
import hmac
import ipaddress
import json
import mimetypes
import os
import pathlib
import secrets
import socket
import sqlite3
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .bounty.bundle import import_bounty_bundle, preflight_bounty_bundle
from .bounty.engine import (
    add_bounty_annotation,
    archive_impossible_bounty,
    cached_resolve_repo_root,
    create_and_run_bounty,
    create_dag_bounties,
    dismiss_bounty_annotation,
    doctor_preflight,
    get_attention_inbox,
    get_bounty_linkage,
    get_dag_bounties_status,
    get_multi_repo_attention_inbox,
    inspect_bounty,
    invalidate_bounty_read_caches,
    list_bounties_payload,
    list_bounty_annotations,
    list_multi_repo_bounties_payload,
    merge_bounty,
    open_bounty_in_antigravity,
    pause_bounty,
    purge_bounty,
    replay_bounty_or_dag,
    request_targeted_fix,
    resolve_attention_inbox_batch,
    resume_bounty,
    revert_bounty,
    steer_bounty,
    verify_bounty,
)
from .bounty.ledger import BountyLedger
from .bounty.models import BountyError, compute_repo_hash, resolve_agent_lens_home, resolve_repo_root, sanitize_bounty_id
from .bounty.policy import load_gate_policy
from .bounty.visual import capture_visual_diff, resolve_artifact_file
from .config_scanner import invalidate_config_scanner_cache, scan_global_baseline, scan_workspaces
from .schema import to_file_url
from .session_store import SessionStore, cached_run_audit, invalidate_session_store_caches, is_valid_session_id
from .settings import DEFAULT_SETTINGS, load_settings
from .skill_manager import SkillManager, invalidate_manage_inventory_cache

_SERVER_CACHE_LOCK = threading.Lock()
_STATIC_FILE_CACHE: Dict[str, Tuple[int, int, str, bytes]] = {}
_RECENT_WORK_INFLIGHT: Dict[Tuple[Any, ...], Tuple[threading.Event, List[Optional[bytes]]]] = {}
_POLICY_CACHE: Dict[str, Tuple[Tuple[Tuple[str, int, int], ...], float, Dict[str, Any]]] = {}
_POLICY_CACHE_TTL_SEC = 5.0
_MAX_STATIC_CACHE_ENTRIES = 128

DEFAULT_HOST = DEFAULT_SETTINGS["server"]["host"]
DEFAULT_PORT = DEFAULT_SETTINGS["server"]["port"]
MAX_POST_BODY_BYTES = 1024 * 1024
MAX_INSPECT_POST_BODY_BYTES = 16 * 1024 * 1024
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_STATIC_DIR = REPO_ROOT / "web" / "dist"

_SECRET_NAME_PATTERNS = (
    ".env", ".env.*", ".netrc", ".npmrc", ".pypirc", "id_rsa", "id_rsa.*", "id_ed25519", "id_ed25519.*",
    "id_ecdsa", "id_dsa", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*secret*.json", "*secret*.yaml",
    "*secret*.yml", "*credential*.json", "oauth_creds.json", "token.json", "auth.json", "service-account*.json",
)
_BLOCKED_DIR_PARTS = {".ssh", ".aws", ".gnupg", ".kube"}
_BINARY_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".pb", ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".gz", ".tar", ".wasm"}


def _server_stat_sig(paths: Sequence[str]) -> Tuple[Tuple[str, int, int], ...]:
    out: List[Tuple[str, int, int]] = []
    for p in paths:
        try:
            st = os.stat(p)
            out.append((p, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            out.append((p, 0, 0))
    return tuple(out)


def _cached_load_gate_policy(eff_repo: pathlib.Path) -> Dict[str, Any]:
    repo_key = str(eff_repo)
    rules_dir = eff_repo / ".harness" / "rules"
    watched = [str(eff_repo / ".harness" / "manifest.json"), str(rules_dir)]
    try:
        if rules_dir.is_dir() and not rules_dir.is_symlink():
            watched.extend(str(rf) for rf in sorted(rules_dir.iterdir(), key=lambda p: p.name) if rf.suffix.lower() in (".yml", ".yaml"))
    except OSError:
        watched = watched
    sig = _server_stat_sig(watched)
    now = time.monotonic()
    with _SERVER_CACHE_LOCK:
        hit = _POLICY_CACHE.get(repo_key)
        if hit is not None and hit[0] == sig and (now - hit[1]) < _POLICY_CACHE_TTL_SEC:
            return hit[2]
    payload = load_gate_policy(eff_repo)
    with _SERVER_CACHE_LOCK:
        if len(_POLICY_CACHE) >= 32:
            _POLICY_CACHE.clear()
        _POLICY_CACHE[repo_key] = (sig, time.monotonic(), payload)
    return payload


def _invalidate_bounty_post_caches() -> None:
    invalidate_bounty_read_caches()
    invalidate_session_store_caches()
    with _SERVER_CACHE_LOCK:
        _POLICY_CACHE.clear()


def _invalidate_manage_post_caches() -> None:
    invalidate_config_scanner_cache()
    invalidate_manage_inventory_cache()
    invalidate_session_store_caches()


def _is_within_root(target_real: str, root_real: str) -> bool:
    if not root_real:
        return False
    norm = root_real.rstrip(os.sep)
    return target_real == norm or target_real.startswith(norm + os.sep)


def _is_secret_path(path_obj: pathlib.Path) -> bool:
    if any(p.lower() in _BLOCKED_DIR_PARTS for p in path_obj.parts):
        return True
    name_low = path_obj.name.lower()
    return any(fnmatch.fnmatch(name_low, pat) for pat in _SECRET_NAME_PATTERNS)


def _repo_extra_paths(repo_path: Optional[pathlib.Path]) -> Optional[List[pathlib.Path]]:
    return [pathlib.Path(repo_path).expanduser()] if repo_path is not None else None


def _norm_repo_key(path_str: str) -> str:
    real = os.path.realpath(path_str)
    return real.casefold() if os.name == "posix" and os.uname().sysname.lower() == "darwin" else real


def _resolve_allowed_bounty_repos(
    store: SessionStore,
    default_repo: Optional[pathlib.Path],
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> List[pathlib.Path]:
    worktrees_real = os.path.realpath(str(resolve_agent_lens_home(agent_lens_home) / "worktrees"))
    candidates: List[Tuple[pathlib.Path, bool]] = []
    if default_repo is not None:
        candidates.append((pathlib.Path(default_repo).expanduser(), True))
    for ws in scan_workspaces(store.home_dir, store.code_root, store.gemini_dir, extra_paths=_repo_extra_paths(default_repo)):
        fp = str(ws.get("fullPath") or "").strip()
        if fp:
            candidates.append((pathlib.Path(fp).expanduser(), False))

    allowed: List[pathlib.Path] = []
    seen: set[str] = set()
    for cand, is_default in candidates:
        try:
            if not cand.exists() or (not is_default and not (cand / ".git").exists()):
                continue
            resolved = cached_resolve_repo_root(cand)
            resolved_real = os.path.realpath(str(resolved))
        except (BountyError, OSError):
            continue
        if not is_default and _is_within_root(resolved_real, worktrees_real):
            continue
        key = _norm_repo_key(resolved_real)
        if key not in seen:
            seen.add(key)
            allowed.append(resolved)
    return allowed


def _match_allowed_repo(raw_repo: str, allowed_repos: Sequence[pathlib.Path]) -> pathlib.Path:
    cleaned = str(raw_repo or "").strip()
    if cleaned:
        req_key = _norm_repo_key(os.path.expanduser(cleaned))
        for allowed in allowed_repos:
            if _norm_repo_key(str(allowed)) == req_key:
                return allowed
    raise BountyError("repo_not_allowed", "Requested repo path is outside discovered local git repositories.", status_code=403)


def _resolve_bounty_target_repo(
    store: SessionStore,
    default_repo: Optional[pathlib.Path],
    bounty_id: str,
    *,
    raw_repo: str = "",
    agent_lens_home: Optional[pathlib.Path] = None,
) -> pathlib.Path:
    allowed = _resolve_allowed_bounty_repos(store, default_repo, agent_lens_home=agent_lens_home)
    req_repo = str(raw_repo or "").strip()
    if req_repo and req_repo.lower() != "all":
        return _match_allowed_repo(req_repo, allowed)
    try:
        default_eff: Optional[pathlib.Path] = cached_resolve_repo_root(default_repo)
    except BountyError:
        default_eff = allowed[0] if allowed else None

    ordered = ([default_eff] if default_eff is not None else []) + [
        rp for rp in allowed if default_eff is None or _norm_repo_key(str(rp)) != _norm_repo_key(str(default_eff))
    ]
    if ordered and bounty_id:
        hash_to_repo: Dict[str, pathlib.Path] = {}
        ordered_hashes: List[str] = []
        for rp in ordered:
            rh = compute_repo_hash(rp)
            if rh not in hash_to_repo:
                hash_to_repo[rh] = rp
                ordered_hashes.append(rh)
        found_all = BountyLedger(resolve_agent_lens_home(agent_lens_home)).find_bounty_repo_hashes(bounty_id, ordered_hashes)
        if len(found_all) > 1:
            raise BountyError(
                "ambiguous_bounty_id",
                f"Bounty '{bounty_id}' exists in multiple repositories; specify repoPath or repoId.",
                status_code=409,
                extra={"bountyId": bounty_id, "matchingRepos": [str(hash_to_repo[rh]) for rh in found_all if rh in hash_to_repo]},
            )
        if len(found_all) == 1 and found_all[0] in hash_to_repo:
            return hash_to_repo[found_all[0]]
    return default_eff if default_eff is not None else cached_resolve_repo_root(default_repo)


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
    "/api/attention",
    "/api/postmortem/draft",
    "/api/observer/status",
    "/api/observer/install",
    "/api/observer/uninstall",
    "/api/observer/consume",
    "/api/bridge/capabilities",
    "/api/bridge/snapshot",
    "/api/bridge/focus",
    "/api/bounties/inbox/batch",
    "/api/usage",
    "/api/usage/day",
    "/api/usage/summary",
    "/api/usage/pricing",
})

_SENSITIVE_BOUNTY_POST_EXACT_PATHS = frozenset({
    "/api/bounties",
    "/api/bounties/dag",
    "/api/bounties/bundle/import",
})

_SENSITIVE_BOUNTY_SUFFIXES = (
    "/inspect",
    "/resume",
    "/merge",
    "/purge",
    "/pause",
    "/revert",
    "/request-fix",
    "/impossible",
    "/verify",
    "/replay",
    "/visual-diff",
    "/dismiss",
    "/open",
)


def _is_strict_option2_path(path: str) -> bool:
    return path in _STRICT_OPTION2_EXACT_PATHS or (path.startswith("/api/bounties/") and path.endswith("/steer"))


def _is_sensitive_bounty_path(path: str, verb: str = "") -> bool:
    if path == "/api/bounties/inbox":
        return True
    if path == "/api/bounties/bundle/preflight":
        return False
    v = verb.upper()
    if v == "POST" and (path == "/api/bounties" or path.startswith("/api/bounties/")):
        return True
    if path in _SENSITIVE_BOUNTY_POST_EXACT_PATHS:
        return v in ("POST", "OPTIONS")
    if path.startswith("/api/bounties/") and path.endswith("/annotations"):
        return v in ("POST", "OPTIONS")
    return path.startswith("/api/bounties/") and any(path.endswith(sfx) for sfx in _SENSITIVE_BOUNTY_SUFFIXES)


def _is_sensitive_matter_path(path: str, verb: str = "") -> bool:
    if not (path == "/api/matters" or path.startswith("/api/matters/")):
        return False
    return verb.upper() in ("POST", "OPTIONS")


def _uses_no_cors_strict_policy(path: str, verb: str = "") -> bool:
    return (
        _is_strict_option2_path(path)
        or _is_sensitive_bounty_path(path, verb=verb)
        or _is_sensitive_matter_path(path, verb=verb)
    )


def _is_loopback_peer(client_address: str) -> bool:
    raw = str(client_address or "").strip()
    if not raw:
        return False
    if raw.lower() == "localhost":
        return True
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
    headers = {"Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Access-Control-Allow-Headers": "Content-Type", "Vary": "Origin"}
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
        return bool(
            expected_local_token
            and local_token
            and hmac.compare_digest(str(local_token), str(expected_local_token))
        )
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
        raise BountyError(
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


def _bounty_error_response(exc: BountyError, origin: str = "") -> Tuple[int, Dict[str, str], bytes]:
    return _json_response(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra}, origin=origin)


def _static_response(req_path: str, static_dir: Optional[pathlib.Path], origin: str = "") -> Tuple[int, Dict[str, str], bytes]:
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
    with _SERVER_CACHE_LOCK:
        hit = _STATIC_FILE_CACHE.get(target_str)
    if hit is not None and hit[:2] == sig:
        ctype, data = hit[2], hit[3]
    else:
        try:
            data = target.read_bytes()
        except OSError:
            return _json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "static_read_failed"}, origin=origin)
        ctype = mimetypes.guess_type(target_str)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json", "image/svg+xml"):
            ctype = f"{ctype}; charset=utf-8"
        if len(data) <= 4 * 1024 * 1024:
            with _SERVER_CACHE_LOCK:
                if len(_STATIC_FILE_CACHE) >= _MAX_STATIC_CACHE_ENTRIES:
                    _STATIC_FILE_CACHE.clear()
                _STATIC_FILE_CACHE[target_str] = (sig[0], sig[1], ctype, data)
    headers = {"Content-Type": ctype, "Content-Length": str(len(data))}
    if target.name == "index.html":
        headers["Cache-Control"] = "no-cache"
    return int(HTTPStatus.OK), headers, data


def _make_manager(store: SessionStore, skill_manager: Optional[SkillManager]) -> SkillManager:
    if skill_manager is not None:
        return skill_manager
    cfg = load_settings(home_dir=store.home_dir, cli_overrides={"code_root": store.code_root})
    return SkillManager(
        home_dir=store.home_dir, code_root=store.code_root, global_agents_dir=store.global_agents_dir,
        gemini_dir=store.gemini_dir, store_dir=cfg.store_dir, backup_root=cfg.backup_root,
    )


def _opt_str(val: Any) -> Optional[str]:
    return val.strip() if isinstance(val, str) and val.strip() else None


def _str_list(val: Any) -> Optional[List[str]]:
    return [x.strip() for x in val if isinstance(x, str) and x.strip()] if isinstance(val, list) else None


def _q1(query: Dict[str, List[str]], key: str, default: str = "") -> str:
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


def _handle_bounty_post(
    path: str, payload: Dict[str, Any], query: Dict[str, List[str]], store: SessionStore,
    repo_path: Optional[pathlib.Path], agent_lens_home: Optional[pathlib.Path], origin: str,
) -> Tuple[int, Dict[str, str], bytes]:
    is_mutating = not (path.endswith("/open") or path == "/api/bounties/bundle/preflight")
    raw_post_repo = str(payload.get("repoPath") or _q1(query, "repo") or "").strip()

    def _collection_repo() -> pathlib.Path:
        if raw_post_repo:
            if raw_post_repo.lower() == "all":
                raise BountyError("repo_not_allowed", "A specific discovered git repository is required; 'all' is not a valid target repository.", status_code=403)
            return _match_allowed_repo(raw_post_repo, _resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home))
        return cached_resolve_repo_root(repo_path)

    def _item_repo(bid: str) -> pathlib.Path:
        return _resolve_bounty_target_repo(store, repo_path, bid, raw_repo=raw_post_repo, agent_lens_home=agent_lens_home)

    def _bundle_default_repo(allowed: Sequence[pathlib.Path]) -> Optional[pathlib.Path]:
        raw = str(payload.get("defaultRepo") or raw_post_repo or "").strip()
        if raw.lower() == "all":
            raw = ""
        return _match_allowed_repo(raw, allowed) if raw else (cached_resolve_repo_root(repo_path) if repo_path is not None else None)

    try:
        if path == "/api/bounties":
            raw_inv = payload.get("hardInvariants")
            inv_list = [ln.strip() for ln in raw_inv.splitlines() if ln.strip()] if isinstance(raw_inv, str) else (_str_list(raw_inv) or [])
            launch_mode = _opt_str(payload.get("launchMode")) or "background"
            run_sync = _strict_bool(payload, "sync", False)
            auto_merge = _strict_bool(payload, "autoMerge", False)
            res = create_and_run_bounty(
                _collection_repo(),
                mode=str(payload.get("mode") or ""), objective=str(payload.get("objective") or ""),
                hard_invariants=inv_list, bounty_id=_opt_str(payload.get("id")),
                max_strikes=payload.get("maxStrikes", 2), oracle_cmd=_opt_str(payload.get("oracleCmd")),
                protected_paths=_str_list(payload.get("protectedPaths")),
                idle_timeout_sec=payload.get("idleTimeoutSec"), max_timeout_sec=payload.get("maxTimeoutSec"),
                execution_backend=_opt_str(payload.get("executionBackend")) or "auto",
                execution_policy=_opt_str(payload.get("executionPolicy")) or "turbo",
                launch_mode=launch_mode, parent_id=str(payload.get("parentId") or ""),
                dag_id=str(payload.get("dagId") or ""), depends_on=_str_list(payload.get("dependsOn")),
                dependency_policy=str(payload.get("dependencyPolicy") or "merged"),
                auto_merge=auto_merge,
                allowed_sensitive_paths=_str_list(payload.get("allowedSensitivePaths")),
                isolation_mode=str(payload.get("isolationMode") or "best_effort"),
                matter_code=payload["matterCode"] if "matterCode" in payload else payload.get("matter_code"),
                run_sync=run_sync, agent_lens_home=agent_lens_home,
            )
            return _json_response_no_cors(HTTPStatus.OK if (run_sync or launch_mode == "open_app") else HTTPStatus.ACCEPTED, res)

        if path == "/api/bounties/bundle/preflight":
            allowed = _resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home)
            report = preflight_bounty_bundle(
                str(payload.get("content") or ""), default_repo=_bundle_default_repo(allowed),
                allowed_repos=allowed, agent_lens_home=agent_lens_home, format_hint=str(payload.get("format") or "auto"),
            )
            return _json_response(HTTPStatus.OK, report, origin=origin)

        if path == "/api/bounties/bundle/import":
            allowed = _resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home)
            raw_pre = payload.get("preAuthorizedPaths")
            pre_map = {str(k).strip(): _str_list(v) or [] for k, v in raw_pre.items() if str(k).strip() and isinstance(v, list)} if isinstance(raw_pre, dict) else None
            run_sync = _strict_bool(payload, "sync", False)
            apply_suggested_chain = _strict_bool(payload, "applySuggestedChain", False)
            defer_protected = _strict_bool(payload, "deferProtected", False)
            paused_only = _strict_bool(payload, "pausedOnly", False)
            dry_run = _strict_bool(payload, "dryRun", False)
            res = import_bounty_bundle(
                str(payload.get("content") or ""), default_repo=_bundle_default_repo(allowed),
                allowed_repos=allowed, agent_lens_home=agent_lens_home, format_hint=str(payload.get("format") or "auto"),
                selected_ids=_str_list(payload.get("selectedIds")), deferred_ids=_str_list(payload.get("deferredIds")),
                pre_authorized_paths=pre_map, apply_suggested_chain=apply_suggested_chain,
                defer_protected=defer_protected, paused_only=paused_only,
                dry_run=dry_run, run_sync=run_sync,
            )
            return _json_response_no_cors(HTTPStatus.OK if (run_sync or res.get("dryRun")) else HTTPStatus.ACCEPTED, res)

        if path == "/api/bounties/dag":
            run_sync = _strict_bool(payload, "sync", False)
            res = create_dag_bounties(
                _collection_repo(), dag_id=_opt_str(payload.get("dagId")),
                nodes=payload.get("nodes") if isinstance(payload.get("nodes"), list) else [],
                run_sync=run_sync, agent_lens_home=agent_lens_home,
            )
            return _json_response_no_cors(HTTPStatus.OK if run_sync else HTTPStatus.ACCEPTED, res)

        if path.startswith("/api/bounties/dag/") and path.endswith("/replay"):
            force_reverify = _strict_bool(payload, "forceReverify", False)
            run_sync = _strict_bool(payload, "sync", False)
            res = replay_bounty_or_dag(
                _collection_repo(), idempotency_key=str(payload.get("idempotencyKey") or ""),
                dag_id=_sub_id(path, "/api/bounties/dag/", "/replay"),
                force_reverify=force_reverify,
                run_sync=run_sync, agent_lens_home=agent_lens_home,
            )
            return _json_response_no_cors(HTTPStatus.OK, res)

        if path == "/api/bounties/inbox/batch":
            risk_ack_flag = _strict_bool(payload, "riskAcknowledge", False)
            persist_ack_flag = _strict_bool(payload, "persistRiskAck", False)
            sync_flag = _strict_bool(payload, "sync", False)
            action_str = str(payload.get("action") or "").strip().lower()
            raw_items = payload.get("items")
            structured_items = [x for x in raw_items if isinstance(x, dict)] if isinstance(raw_items, list) else []
            ids_list = _str_list(payload.get("bountyIds")) or []
            if action_str != "dismiss" and not structured_items:
                raise BountyError(
                    "reviewed_state_required",
                    "Consequential batch actions require structured items with repoId/repoPath, bountyId, attentionId, expectedRevision, and expectedStatus.",
                    status_code=400,
                )
            kw = dict(
                action=str(payload.get("action") or ""),
                steering_note=str(payload.get("steeringNote") or ""),
                risk_acknowledge=risk_ack_flag,
                persist_risk_ack=persist_ack_flag,
                require_reviewed_state=True,
                run_sync=sync_flag,
                agent_lens_home=agent_lens_home,
            )
            allowed_repos = _resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home)
            repo_by_hash = {compute_repo_hash(rp): rp for rp in allowed_repos}

            if structured_items:
                grouped_items: Dict[pathlib.Path, List[Dict[str, Any]]] = {}
                for it in structured_items:
                    bid = str(it.get("bountyId") or it.get("id") or "").strip()
                    if not bid:
                        raise BountyError("missing_bounty_id", "Each batch item must include bountyId.", status_code=400)
                    it_repo_path = str(it.get("repoPath") or "").strip()
                    it_repo_id = str(it.get("repoId") or "").strip()
                    if it_repo_path:
                        target_rp = _match_allowed_repo(it_repo_path, allowed_repos)
                    elif it_repo_id:
                        if it_repo_id not in repo_by_hash:
                            raise BountyError("repo_not_allowed", f"Unknown repoId '{it_repo_id}'.", status_code=403)
                        target_rp = repo_by_hash[it_repo_id]
                    elif raw_post_repo and raw_post_repo.lower() != "all":
                        target_rp = _collection_repo()
                    else:
                        target_rp = _item_repo(bid)
                    grouped_items.setdefault(target_rp, []).append(it)
                if len(grouped_items) == 1:
                    only_rp, gitems = next(iter(grouped_items.items()))
                    return _json_response_no_cors(HTTPStatus.OK, resolve_attention_inbox_batch(only_rp, items=gitems, **kw))
                combined = [
                    res_it
                    for rp, gitems in grouped_items.items()
                    for res_it in (resolve_attention_inbox_batch(rp, items=gitems, **kw).get("results") or [])
                ]
                succeeded = sum(1 for item in combined if item.get("ok"))
                return _json_response_no_cors(
                    HTTPStatus.OK,
                    {
                        "ok": succeeded == len(combined), "action": kw["action"], "total": len(combined),
                        "succeeded": succeeded, "failed": len(combined) - succeeded, "results": combined,
                    },
                )

            if raw_post_repo and raw_post_repo.lower() != "all":
                return _json_response_no_cors(HTTPStatus.OK, resolve_attention_inbox_batch(_collection_repo(), bounty_ids=ids_list, **kw))
            grouped: Dict[pathlib.Path, List[str]] = {}
            for bid in ids_list:
                grouped.setdefault(_item_repo(bid), []).append(bid)
            if len(grouped) <= 1:
                only_repo = next(iter(grouped), cached_resolve_repo_root(repo_path))
                return _json_response_no_cors(HTTPStatus.OK, resolve_attention_inbox_batch(only_repo, bounty_ids=ids_list, **kw))
            combined = [it for rp, gids in grouped.items() for it in (resolve_attention_inbox_batch(rp, bounty_ids=gids, **kw).get("results") or [])]
            succeeded = sum(1 for item in combined if item.get("ok"))
            return _json_response_no_cors(HTTPStatus.OK, {
                "ok": succeeded == len(combined), "action": kw["action"], "total": len(combined),
                "succeeded": succeeded, "failed": len(combined) - succeeded, "results": combined,
            })

        if "/annotations/" in path and path.endswith("/dismiss"):
            raw_id_part, ann_part = path[len("/api/bounties/") : -len("/dismiss")].split("/annotations/", 1)
            bid = unquote(raw_id_part).strip("/")
            return _json_response_no_cors(HTTPStatus.OK, dismiss_bounty_annotation(_item_repo(bid), bid, unquote(ann_part).strip("/"), agent_lens_home=agent_lens_home))

        simple_ops = {
            "/verify": verify_bounty, "/merge": merge_bounty, "/purge": purge_bounty,
            "/revert": revert_bounty, "/visual-diff": capture_visual_diff,
        }
        for suffix, fn in simple_ops.items():
            if path.endswith(suffix):
                bid = _sub_id(path, "/api/bounties/", suffix)
                res_simple = fn(_item_repo(bid), bid, agent_lens_home=agent_lens_home)
                if _uses_no_cors_strict_policy(path, verb="POST"):
                    return _json_response_no_cors(HTTPStatus.OK, res_simple)
                return _json_response(HTTPStatus.OK, res_simple, origin=origin)

        if path.endswith("/resume"):
            if "riskAck" in payload and payload.get("riskAck") is not None:
                raise BountyError(
                    "raw_risk_ack_forbidden",
                    "Raw riskAck overrides are not accepted on /resume; acknowledge a reviewed incident via POST /api/bounties/inbox/batch.",
                    status_code=400,
                )
            bid = _sub_id(path, "/api/bounties/", "/resume")
            run_sync = _strict_bool(payload, "sync", False)
            include_open_annotations = _strict_bool(payload, "includeOpenAnnotations", True)
            res = resume_bounty(
                _item_repo(bid), bid, execution_backend=_opt_str(payload.get("executionBackend")) or "auto",
                additional_strikes=payload.get("additionalStrikes"), idle_timeout_sec=payload.get("idleTimeoutSec"),
                max_timeout_sec=payload.get("maxTimeoutSec"), steering_note=str(payload.get("steeringNote") or ""),
                include_open_annotations=include_open_annotations,
                annotation_ids=_str_list(payload.get("annotationIds")),
                risk_ack=None,
                isolation_mode=_opt_str(payload.get("isolationMode")),
                run_sync=run_sync, agent_lens_home=agent_lens_home,
                expected_revision=_opt_str(payload.get("expectedRevision") or payload.get("revision")),
            )
            return _json_response_no_cors(HTTPStatus.OK if run_sync else HTTPStatus.ACCEPTED, res)

        if path.endswith("/pause"):
            bid = _sub_id(path, "/api/bounties/", "/pause")
            return _json_response_no_cors(HTTPStatus.OK, pause_bounty(_item_repo(bid), bid, reason=str(payload.get("reason") or "Paused by user"), agent_lens_home=agent_lens_home))

        if path.endswith("/steer"):
            if "riskAck" in payload and payload.get("riskAck") is not None:
                raise BountyError(
                    "raw_risk_ack_forbidden",
                    "Raw riskAck overrides are not accepted on /steer; acknowledge a reviewed incident via POST /api/bounties/inbox/batch.",
                    status_code=400,
                )
            bid = _sub_id(path, "/api/bounties/", "/steer")
            run_sync = _strict_bool(payload, "sync", False)
            auto_resume = _strict_bool(payload, "autoResume", True)
            interrupt_if_running = _strict_bool(payload, "interruptIfRunning", False)
            raw_cp_id = payload.get("expectedCheckpointId")
            exp_cp_id: Optional[int] = None
            if raw_cp_id is not None:
                if isinstance(raw_cp_id, bool) or not isinstance(raw_cp_id, int) or raw_cp_id < 1:
                    raise BountyError("invalid_checkpoint_id", "expectedCheckpointId must be a positive integer.", status_code=400)
                exp_cp_id = raw_cp_id
            res = steer_bounty(
                _item_repo(bid), bid, steering_note=str(payload.get("steeringNote") or ""),
                auto_resume=auto_resume, interrupt_if_running=interrupt_if_running,
                execution_backend=str(payload.get("executionBackend") or "auto"),
                annotation_ids=_str_list(payload.get("annotationIds")),
                risk_ack=None,
                run_sync=run_sync, agent_lens_home=agent_lens_home,
                expected_checkpoint_id=exp_cp_id,
                expected_revision=_opt_str(payload.get("expectedRevision") or payload.get("revision")),
            )
            return _json_response_no_cors(HTTPStatus.OK if (run_sync or not auto_resume) else HTTPStatus.ACCEPTED, res)

        if path.endswith("/request-fix"):
            bid = _sub_id(path, "/api/bounties/", "/request-fix")
            run_sync = _strict_bool(payload, "sync", False)
            res = request_targeted_fix(
                _item_repo(bid), bid, steering_note=str(payload.get("steeringNote") or ""),
                annotation_ids=_str_list(payload.get("annotationIds")),
                execution_backend=str(payload.get("executionBackend") or "auto"),
                run_sync=run_sync, agent_lens_home=agent_lens_home,
            )
            return _json_response_no_cors(HTTPStatus.OK if run_sync else HTTPStatus.ACCEPTED, res)

        if path.endswith("/replay"):
            bid = _sub_id(path, "/api/bounties/", "/replay")
            force_reverify = _strict_bool(payload, "forceReverify", False)
            run_sync = _strict_bool(payload, "sync", False)
            res = replay_bounty_or_dag(
                _item_repo(bid), idempotency_key=str(payload.get("idempotencyKey") or ""),
                bounty_id=bid, force_reverify=force_reverify,
                run_sync=run_sync, agent_lens_home=agent_lens_home,
            )
            return _json_response_no_cors(HTTPStatus.OK, res)

        if path.endswith("/annotations"):
            bid = _sub_id(path, "/api/bounties/", "/annotations")
            raw_line = payload.get("lineNumber")
            if isinstance(raw_line, bool) or not isinstance(raw_line, int) or raw_line < 1:
                return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_line_number", "message": "lineNumber must be an integer >= 1."})
            res = add_bounty_annotation(
                _item_repo(bid), bid, file_path=str(payload.get("filePath") or ""), line_number=raw_line,
                side=str(payload.get("side") or "new"), comment=str(payload.get("comment") or ""),
                hunk_header=str(payload.get("hunkHeader") or ""), code_anchor=str(payload.get("codeAnchor") or ""),
                author=str(payload.get("author") or "human"), agent_lens_home=agent_lens_home,
            )
            return _json_response_no_cors(HTTPStatus.CREATED, res)

        if path.endswith("/open"):
            bid = _sub_id(path, "/api/bounties/", "/open")
            res = open_bounty_in_antigravity(_item_repo(bid), bid, app_name=_opt_str(payload.get("appName")) or "Antigravity", agent_lens_home=agent_lens_home)
            return _json_response_no_cors(HTTPStatus.OK, res)

        if path.endswith("/impossible"):
            bid = _sub_id(path, "/api/bounties/", "/impossible")
            cleanup_worktree = _strict_bool(payload, "cleanupWorktree", True)
            res = archive_impossible_bounty(_item_repo(bid), bid, cleanup_worktree=cleanup_worktree, agent_lens_home=agent_lens_home)
            return _json_response_no_cors(HTTPStatus.OK, res)

        return _json_response_no_cors(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown_api_endpoint"})
    except BountyError as exc:
        if _uses_no_cors_strict_policy(path, verb="POST"):
            return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        return _bounty_error_response(exc, origin=origin)
    finally:
        if is_mutating:
            _invalidate_bounty_post_caches()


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


def _handle_bounty_get(
    path: str, query: Dict[str, List[str]], store: SessionStore, repo_path: Optional[pathlib.Path],
    mock_only: bool, req_mock_state: str, agent_lens_home: Optional[pathlib.Path], origin: str,
) -> Optional[Tuple[int, Dict[str, str], bytes]]:
    req_repo = _q1(query, "repo").strip()
    repo_display = str(repo_path) if repo_path is not None else "/mock/repo"

    def _repo_or_default(allow_none: bool = False) -> Optional[pathlib.Path]:
        if req_repo and req_repo.lower() != "all":
            return _match_allowed_repo(req_repo, _resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home))
        return repo_path if allow_none else cached_resolve_repo_root(repo_path)

    def _item_repo(bid: str) -> pathlib.Path:
        return _resolve_bounty_target_repo(store, repo_path, bid, raw_repo=req_repo, agent_lens_home=agent_lens_home)

    try:
        if path == "/api/bounties/policy":
            if mock_only:
                from .bounty.mock_fixtures import get_mock_gate_policy_payload
                return _json_response(HTTPStatus.OK, get_mock_gate_policy_payload(repo_path=repo_display), origin=origin)
            return _json_response(HTTPStatus.OK, _cached_load_gate_policy(_repo_or_default()), origin=origin)  # type: ignore[arg-type]

        if path == "/api/bounties/preflight":
            if mock_only:
                from .bounty.mock_fixtures import get_mock_preflight_payload
                return _json_response(HTTPStatus.OK, get_mock_preflight_payload(repo_path=repo_display), origin=origin)
            return _json_response(HTTPStatus.OK, doctor_preflight(_repo_or_default(allow_none=True), agent_lens_home=agent_lens_home), origin=origin)

        if path == "/api/bounties/inbox":
            if mock_only:
                from .bounty.mock_fixtures import get_mock_inbox_payload
                return _json_response_no_cors(HTTPStatus.OK, get_mock_inbox_payload(req_mock_state or "ready_race"))
            if req_repo.lower() == "all":
                return _json_response_no_cors(HTTPStatus.OK, get_multi_repo_attention_inbox(_resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home), agent_lens_home=agent_lens_home))
            return _json_response_no_cors(HTTPStatus.OK, get_attention_inbox(_repo_or_default(), agent_lens_home=agent_lens_home))  # type: ignore[arg-type]

        if path.startswith("/api/bounties/dag/"):
            dag_id = _sub_id(path, "/api/bounties/dag/")
            if mock_only:
                return _json_response(HTTPStatus.OK, {"ok": True, "dagId": dag_id, "topologicalOrder": [], "nodes": [], "edges": []}, origin=origin)
            return _json_response(HTTPStatus.OK, get_dag_bounties_status(_repo_or_default(), dag_id, agent_lens_home=agent_lens_home), origin=origin)  # type: ignore[arg-type]

        if path == "/api/bounties":
            if mock_only:
                from .bounty.mock_fixtures import get_mock_bounties_payload
                return _json_response(HTTPStatus.OK, get_mock_bounties_payload(req_mock_state or "ready_race", repo_path=repo_display, scope="all" if req_repo.lower() == "all" else "repo"), origin=origin)
            allowed = _resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home)
            if req_repo.lower() == "all":
                return _json_response(HTTPStatus.OK, list_multi_repo_bounties_payload(allowed, default_repo=repo_path, agent_lens_home=agent_lens_home), origin=origin)
            target = _match_allowed_repo(req_repo, allowed) if req_repo else cached_resolve_repo_root(repo_path)
            return _json_response(HTTPStatus.OK, list_bounties_payload(target, agent_lens_home=agent_lens_home, allowed_repos=allowed), origin=origin)

        if path.startswith("/api/bounties/") and "/artifacts/" in path[len("/api/bounties/") :]:
            raw_id_part, rel_part = path[len("/api/bounties/") :].split("/artifacts/", 1)
            bid, rel = unquote(raw_id_part).strip("/"), unquote(rel_part).lstrip("/")
            sanitize_bounty_id(bid)
            if mock_only:
                bad = not rel or "\x00" in rel or "\\" in rel or rel.startswith("/") or ".." in rel.split("/") or not rel.endswith(".png")
                return _json_response(HTTPStatus.BAD_REQUEST if bad else HTTPStatus.NOT_FOUND, {"ok": False, "error": "invalid_artifact_path" if bad else "artifact_not_found"}, origin=origin)
            try:
                data = resolve_artifact_file(_item_repo(bid), bid, rel, agent_lens_home=agent_lens_home).read_bytes()
            except OSError:
                return _json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "artifact_read_failed"}, origin=origin)
            return int(HTTPStatus.OK), {**_cors_headers(origin), "Content-Type": "image/png", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Length": str(len(data))}, data

        if path.startswith("/api/bounties/") and path.endswith("/linkage"):
            bid = _sub_id(path, "/api/bounties/", "/linkage")
            if mock_only:
                from .bounty.mock_fixtures import get_mock_linkage_payload
                return _json_response(HTTPStatus.OK, get_mock_linkage_payload(bid), origin=origin)
            return _json_response(HTTPStatus.OK, get_bounty_linkage(_item_repo(bid), bid, agent_lens_home=agent_lens_home), origin=origin)

        if path.startswith("/api/bounties/") and path.endswith("/annotations"):
            bid = _sub_id(path, "/api/bounties/", "/annotations")
            if mock_only:
                return _json_response(HTTPStatus.OK, {"ok": True, "bountyId": bid, "annotations": []}, origin=origin)
            return _json_response(HTTPStatus.OK, list_bounty_annotations(_item_repo(bid), bid, agent_lens_home=agent_lens_home), origin=origin)

        if path.startswith("/api/bounties/") and path.endswith("/inspect"):
            bid = _sub_id(path, "/api/bounties/", "/inspect")
            if mock_only:
                from .bounty.mock_fixtures import get_mock_inspect_payload
                return _json_response_no_cors(HTTPStatus.OK, get_mock_inspect_payload(bid, req_mock_state or None))
            return _json_response_no_cors(HTTPStatus.OK, inspect_bounty(_item_repo(bid), bid, agent_lens_home=agent_lens_home))
    except BountyError as exc:
        if _uses_no_cors_strict_policy(path, verb="GET"):
            return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        return _bounty_error_response(exc, origin=origin)
    return None


def dispatch_request(
    method: str, raw_path: str, store: SessionStore,
    static_dir: Optional[pathlib.Path] = None, origin: str = "", host: str = "",
    body: bytes = b"", skill_manager: Optional[SkillManager] = None,
    body_too_large: bool = False, repo_path: Optional[pathlib.Path] = None,
    mock_only: bool = False, agent_lens_home: Optional[pathlib.Path] = None,
    client_address: str = "127.0.0.1", local_token: str = "",
    expected_local_token: str = "", sec_fetch_site: str = "",
) -> Tuple[int, Dict[str, str], bytes]:
    """Pure in-process HTTP router used by LensRequestHandler and hermetic tests."""
    if not _is_loopback_peer(client_address):
        return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "non_loopback_client_forbidden"})

    verb = method.upper()
    parsed = urlparse(raw_path)
    path, query = parsed.path, parse_qs(parsed.query)
    is_strict_opt2 = _is_strict_option2_path(path)
    is_sensitive_bounty = _is_sensitive_bounty_path(path, verb=verb)
    is_sensitive_matter = _is_sensitive_matter_path(path, verb=verb)
    is_no_cors_route = is_strict_opt2 or is_sensitive_bounty or is_sensitive_matter

    if verb == "OPTIONS":
        if is_no_cors_route:
            if not _is_strict_same_local_origin(host, origin, sec_fetch_site=sec_fetch_site):
                return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "strict_local_origin_required"})
            return int(HTTPStatus.NO_CONTENT), {"Vary": "Origin", "Content-Length": "0"}, b""
        return int(HTTPStatus.NO_CONTENT), {**_cors_headers(origin), "Content-Length": "0"}, b""

    if is_strict_opt2 or is_sensitive_matter or (
        is_sensitive_bounty
        and (bool(host) or bool(origin) or bool(sec_fetch_site) or bool(expected_local_token))
    ):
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

    if verb == "POST":
        if not _is_localhost_host(host) or not _is_localhost_origin(origin):
            if is_no_cors_route:
                return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "csrf_origin_forbidden"})
            return _json_response(HTTPStatus.FORBIDDEN, {"ok": False, "error": "csrf_origin_forbidden"}, origin=origin)
        max_bytes = MAX_INSPECT_POST_BODY_BYTES if path == "/api/skills/inspect" else MAX_POST_BODY_BYTES
        if body_too_large or len(body) > max_bytes:
            resp_fn = _json_response_no_cors if is_no_cors_route else (lambda s, p: _json_response(s, p, origin=origin))
            return resp_fn(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "request_body_too_large"})
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(payload, dict):
                raise ValueError("JSON object expected")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            if is_no_cors_route:
                return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json_body"})
            return _json_response(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json_body"}, origin=origin)

        if mock_only and path == "/api/bounties/bundle/preflight":
            try:
                repo_disp = str(repo_path) if repo_path is not None else "/mock/repo"
                raw_def = str(payload.get("defaultRepo") or payload.get("repoPath") or _q1(query, "repo") or "").strip()
                if raw_def.lower() == "all":
                    raw_def = ""
                report = preflight_bounty_bundle(
                    str(payload.get("content") or ""), default_repo=raw_def or repo_disp,
                    format_hint=str(payload.get("format") or "auto"),
                    mock_repos=[{"repoPath": repo_disp, "repoName": pathlib.Path(repo_disp).name or "agent-lens"}, {"repoPath": "/mock/api-service", "repoName": "api-service"}],
                )
                return _json_response(HTTPStatus.OK, report, origin=origin)
            except BountyError as exc:
                return _bounty_error_response(exc, origin=origin)
        if mock_only and path == "/api/matters/import":
            try:
                dry_run_mock = _strict_bool(payload, "dryRun", False)
            except BountyError as exc:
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
        if mock_only and path.startswith("/api/"):
            if is_no_cors_route:
                return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "mock_only_read_only", "message": "Server is running in read-only --mock-only mode."})
            return _json_response(HTTPStatus.FORBIDDEN, {"ok": False, "error": "mock_only_read_only", "message": "Server is running in read-only --mock-only mode."}, origin=origin)
        if path == "/api/conversations/sync":
            from .session_archive import sync_archive
            return _json_response(HTTPStatus.OK, sync_archive(store.home_dir), origin=origin)
        if path == "/api/usage/pricing":
            from .usage_stats import save_pricing_config
            updated = save_pricing_config(payload, home_dir=store.home_dir)
            return _json_response_no_cors(HTTPStatus.OK, {"ok": True, **updated})
        if path in ("/api/observer/install", "/api/observer/uninstall", "/api/observer/consume"):
            if path == "/api/observer/consume":
                from .live_inbox import consume_live_inbox
                res_consume = consume_live_inbox(agent_lens_home=agent_lens_home)
                return _json_response_no_cors(HTTPStatus.OK if res_consume.get("ok") else HTTPStatus.CONFLICT, res_consume)
            from .observer_config import plan_or_apply_observer_install, uninstall_observer
            cfg = load_settings(home_dir=store.home_dir)
            try:
                confirmed_flag = _strict_bool(payload, "confirmed", False)
                dry_run_flag = _strict_bool(payload, "dryRun", True) if path == "/api/observer/install" else False
            except BountyError as exc:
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
        if path == "/api/matters" or path.startswith("/api/matters/"):
            from .matter_ledger.http_api import handle_matters_post_api
            st, res_obj = handle_matters_post_api(path, payload, home_dir=store.home_dir, default_repo=repo_path)
            return _json_response_no_cors(st, res_obj)
        if path == "/api/bounties" or path.startswith("/api/bounties/"):
            return _handle_bounty_post(path, payload, query, store, repo_path, agent_lens_home, origin)
        return _handle_manage_post(path, payload, store, skill_manager, repo_path, origin)

    if verb != "GET":
        return _json_response(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "method_not_allowed"}, origin=origin)

    req_mock_state = _q1(query, "mockState").strip()
    if req_mock_state and not mock_only and path.startswith("/api/"):
        if is_no_cors_route:
            return _json_response_no_cors(HTTPStatus.FORBIDDEN, {"ok": False, "error": "mock_mode_disabled", "message": "Mock fixtures are only reachable when server is started with --mock-only."})
        return _json_response(HTTPStatus.FORBIDDEN, {"ok": False, "error": "mock_mode_disabled", "message": "Mock fixtures are only reachable when server is started with --mock-only."}, origin=origin)

    if path == "/api/health":
        return _json_response(HTTPStatus.OK, {"ok": True, "status": "ok", "mockOnly": True} if mock_only else store.get_health(), origin=origin)

    if path in ("/api/recent-work", "/api/recent-work/session"):
        if mock_only:
            return _json_response(HTTPStatus.NOT_FOUND, {"error": "offline_only"}, origin=origin)
        if not _is_localhost_host(host) or not _is_localhost_origin(origin):
            return _json_response(HTTPStatus.FORBIDDEN, {"error": "local_only"})
        from .reading_context import conversation, overview
        try:
            if path.endswith("/session"):
                if not host or (origin and urlparse(origin).netloc.lower() != host.lower()):
                    return _json_response(HTTPStatus.FORBIDDEN, {"error": "local_only"})
                result = conversation(store.home_dir, revision=_q1(query, "revision"), token=_q1(query, "ref"),
                                      sid=_q1(query, "id"), turn=int(_q1(query, "turn")))
                return _json_response(HTTPStatus.OK, result, origin=origin)
            else:
                view_mode = _q1(query, "view")
                flight_key = (id(store), str(store.home_dir), view_mode)
                is_owner = False
                wait_ev: Optional[threading.Event] = None
                flight_slot: Optional[List[Optional[bytes]]] = None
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
                        return _json_bytes_response(HTTPStatus.OK, flight_slot[0], origin=origin)
                try:
                    result = overview(store.home_dir)
                    if view_mode == "reading":
                        # Only the source page needs transcript bodies.
                        for row in result["evidence"].values():
                            row.pop("question", None)
                            row.pop("answer", None)
                    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    if is_owner and flight_slot is not None:
                        flight_slot[0] = encoded
                    return _json_bytes_response(HTTPStatus.OK, encoded, origin=origin)
                finally:
                    if is_owner:
                        with _SERVER_CACHE_LOCK:
                            done_rw = _RECENT_WORK_INFLIGHT.pop(flight_key, None)
                        if done_rw is not None:
                            done_rw[0].set()
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            return _json_response(HTTPStatus.CONFLICT, {"error": "recent_work_unavailable"}, origin=origin)

    if path in ("/api/replay", "/api/replay/links", "/api/replay/source") and not mock_only:
        from .matter_ledger.replay import cited_source, published, session_links
        try:
            if path == "/api/replay/source":
                text = cited_source(store.home_dir, _q1(query, "hash"), int(_q1(query, "ref")))
                return _json_response(HTTPStatus.OK, {"text": text}, origin=origin)
            if path == "/api/replay/links":
                return _json_response(HTTPStatus.OK, {"links": session_links(store.home_dir)}, origin=origin)
            replay = published(store.home_dir, _q1(query, "engine"))
        except (ValueError, OSError, KeyError, sqlite3.Error):
            return _json_response(HTTPStatus.CONFLICT, {"error": "invalid_replay"}, origin=origin)
        return _json_response(HTTPStatus.OK, {"replay": replay}, origin=origin)

    if path == "/api/conversations":
        if mock_only:
            from .bounty.mock_fixtures import get_mock_conversations_payload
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
        result = browse(store.home_dir, query=_q1(query, "q"), app=_q1(query, "app"),
                        system=_q1(query, "system") == "1", offset=_int_or(_q1(query, "offset"), 0) or 0,
                        sid=_q1(query, "id"), turn=_int_or(_q1(query, "turn"), 1) or 1)
        return _json_response(HTTPStatus.OK, result, origin=origin)

    if path == "/api/matters" or path.startswith("/api/matters/"):
        inc_resolved = _q1(query, "includeResolved", "1").strip().lower() not in ("0", "false", "no")
        if path == "/api/matters":
            if mock_only:
                from .bounty.mock_fixtures import get_mock_matters_payload
                try:
                    return _json_response(HTTPStatus.OK, get_mock_matters_payload(req_mock_state or None, include_resolved=inc_resolved), origin=origin)
                except BountyError as exc:
                    return _bounty_error_response(exc, origin=origin)
            from .matter_ledger.http_api import list_matters_api_payload
            return _json_response(HTTPStatus.OK, list_matters_api_payload(home_dir=store.home_dir, include_resolved=inc_resolved), origin=origin)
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
                from .bounty.mock_fixtures import get_mock_matters_discover_payload
                try:
                    return _json_response(HTTPStatus.OK, get_mock_matters_discover_payload(q_str, req_mock_state or None), origin=origin)
                except BountyError as exc:
                    return _bounty_error_response(exc, origin=origin)
            from .matter_ledger.http_api import discover_matters_api_payload
            return _json_response(HTTPStatus.OK, discover_matters_api_payload(q_str, matter_code=code_str, home_dir=store.home_dir), origin=origin)
        code_seg = _sub_id(path, "/api/matters/")
        if not code_seg or "/" in code_seg:
            return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown_api_endpoint"}, origin=origin)
        if mock_only:
            from .bounty.mock_fixtures import get_mock_matter_detail_payload
            try:
                st_m, body_m = get_mock_matter_detail_payload(code_seg, req_mock_state or None)
                return _json_response(st_m, body_m, origin=origin)
            except BountyError as exc:
                return _bounty_error_response(exc, origin=origin)
        from .matter_ledger.http_api import get_matter_detail_api_payload
        st_d, body_d = get_matter_detail_api_payload(code_seg, home_dir=store.home_dir)
        return _json_response(st_d, body_d, origin=origin)

    if path == "/api/bounties" or path.startswith("/api/bounties/"):
        bounty_resp = _handle_bounty_get(path, query, store, repo_path, mock_only, req_mock_state, agent_lens_home, origin)
        if bounty_resp is not None:
            return bounty_resp

    if path == "/api/activity/preview" and not mock_only:
        from .activity import recent_exchange
        return _json_response(HTTPStatus.OK, {"preview": recent_exchange(store, _q1(query, "id"))}, origin=origin)

    if path == "/api/activity" and not mock_only:
        from .activity import recent_sessions
        return _json_response(HTTPStatus.OK, recent_sessions(store), origin=origin)

    if path == "/api/usage":
        if mock_only:
            from .bounty.mock_fixtures import get_mock_usage_payload
            try:
                return _json_response_no_cors(
                    HTTPStatus.OK,
                    get_mock_usage_payload(
                        req_mock_state or "ready_race",
                        range_key=_q1(query, "range", "7d"),
                        agent=_q1(query, "agent"),
                    ),
                )
            except BountyError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        from .usage_stats import get_usage_dashboard
        return _json_response_no_cors(
            HTTPStatus.OK,
            get_usage_dashboard(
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
            ),
        )

    if path == "/api/usage/day":
        start_d = _q1(query, "date") or _q1(query, "start")
        end_d = _q1(query, "endDate") or _q1(query, "end")
        if mock_only:
            from .bounty.mock_fixtures import get_mock_usage_day_payload
            try:
                return _json_response_no_cors(
                    HTTPStatus.OK,
                    get_mock_usage_day_payload(start_d or "2026-12-25", end_d, req_mock_state or "ready_race"),
                )
            except BountyError as exc:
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
            from .bounty.mock_fixtures import get_mock_usage_summary_payload
            try:
                return _json_response_no_cors(
                    HTTPStatus.OK,
                    get_mock_usage_summary_payload(req_mock_state or "ready_race"),
                )
            except BountyError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        from .usage_stats import get_usage_summary
        return _json_response_no_cors(
            HTTPStatus.OK,
            get_usage_summary(
                store.home_dir,
                agent_lens_home=agent_lens_home,
                force_refresh=_q1(query, "refresh", "0").strip().lower() in ("1", "true", "yes"),
            ),
        )

    if path == "/api/attention":
        if mock_only:
            from .bounty.mock_fixtures import get_mock_attention_payload
            try:
                return _json_response_no_cors(HTTPStatus.OK, get_mock_attention_payload(req_mock_state or "ready_race"))
            except BountyError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        from .attention import build_attention_projection
        allowed_repos = _resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home)
        return _json_response_no_cors(
            HTTPStatus.OK,
            build_attention_projection(store, allowed_repos=allowed_repos, agent_lens_home=agent_lens_home),
        )

    if path == "/api/postmortem/draft":
        kind = _q1(query, "kind", "session").strip().lower()
        target_id = _q1(query, "id").strip()
        if not target_id:
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing_id"})
        if kind not in ("session", "bounty"):
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_postmortem_kind"})
        if kind == "session" and not is_valid_session_id(target_id):
            return _json_response_no_cors(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_session_id"})
        if mock_only:
            from .bounty.mock_fixtures import get_mock_postmortem_draft_payload
            try:
                return _json_response_no_cors(HTTPStatus.OK, get_mock_postmortem_draft_payload(kind, target_id))
            except BountyError as exc:
                return _json_response_no_cors(exc.status_code, {"ok": False, "error": exc.code, "message": exc.message, **exc.extra})
        from .postmortem import build_bounty_postmortem_draft, build_session_postmortem_draft
        if kind == "bounty":
            from .bounty.attention_read import read_bounty_postmortem_source
            allowed_repos = _resolve_allowed_bounty_repos(store, repo_path, agent_lens_home=agent_lens_home)
            st_pm, pm_src, pm_err = read_bounty_postmortem_source(
                allowed_repos,
                target_id,
                raw_repo=_q1(query, "repo").strip(),
                agent_lens_home=agent_lens_home,
            )
            if st_pm != 200 or pm_src is None:
                return _json_response_no_cors(st_pm, {"ok": False, "error": pm_err or "bounty_not_found"})
            return _json_response_no_cors(HTTPStatus.OK, build_bounty_postmortem_draft(pm_src))
        detail = store.get_session_detail(target_id, repo_path=repo_path, agent_lens_home=agent_lens_home, _no_copy=True)
        if detail is None:
            return _json_response_no_cors(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found"})
        return _json_response_no_cors(HTTPStatus.OK, build_session_postmortem_draft(detail))

    if path == "/api/observer/status":
        if mock_only:
            from .bounty.mock_fixtures import get_mock_observer_status_payload
            return _json_response_no_cors(HTTPStatus.OK, get_mock_observer_status_payload())
        from .observer_config import get_observer_status
        return _json_response_no_cors(HTTPStatus.OK, get_observer_status(store.home_dir, agent_lens_home=agent_lens_home))

    if path == "/api/bridge/capabilities":
        if mock_only:
            from .bounty.mock_fixtures import get_mock_bridge_capabilities_payload
            return _json_response_no_cors(HTTPStatus.OK, get_mock_bridge_capabilities_payload())
        from .bridge import probe_bridge_capabilities
        return _json_response_no_cors(HTTPStatus.OK, probe_bridge_capabilities(include_panes=_q1(query, "panes", "1") != "0"))

    if path == "/api/bridge/snapshot":
        if mock_only:
            from .bounty.mock_fixtures import get_mock_bridge_snapshot_payload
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
            from .bounty.mock_fixtures import get_mock_snapshot_payload
            try:
                return _json_response(HTTPStatus.OK, get_mock_snapshot_payload(req_mock_state or None, limit=_int_or(raw_limit, None), include_system=inc_sys), origin=origin)
            except BountyError as exc:
                return _bounty_error_response(exc, origin=origin)
        cfg = load_settings(home_dir=store.home_dir)
        return _json_response(HTTPStatus.OK, store.get_snapshot(
            limit=_int_or(raw_limit, cfg.snapshot_sessions) or cfg.snapshot_sessions,
            include_system=inc_sys, repo_path=repo_path, agent_lens_home=agent_lens_home,
            worktree_filter=_q1(query, "worktree").strip() or None,
            bounty_filter=_q1(query, "bounty").strip() or None,
            session_filter=_q1(query, "session").strip() or None, _no_copy=True,
        ), origin=origin)

    if path == "/api/manage/inventory":
        if mock_only:
            from .bounty.mock_fixtures import get_mock_manage_inventory_payload
            return _json_response(HTTPStatus.OK, get_mock_manage_inventory_payload(), origin=origin)
        manager = _make_manager(store, skill_manager)
        global_baseline = scan_global_baseline(home_dir=store.home_dir, gemini_dir=store.gemini_dir, global_agents_dir=store.global_agents_dir, code_root=store.code_root)
        workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir, extra_paths=_repo_extra_paths(repo_path))
        findings = cached_run_audit(home_dir=store.home_dir, code_root=store.code_root, global_agents_dir=store.global_agents_dir, gemini_dir=store.gemini_dir, workspaces=workspaces)
        base_inv = manager.get_manage_inventory(workspaces, global_baseline, findings, _no_copy=True)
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

    if path == "/api/bundle/export":
        if mock_only:
            from .bounty.mock_fixtures import get_mock_bundle_export_payload
            return _json_response(HTTPStatus.OK, get_mock_bundle_export_payload(), origin=origin)
        workspaces = scan_workspaces(store.home_dir, store.code_root, store.gemini_dir, extra_paths=_repo_extra_paths(repo_path))
        return _json_response(HTTPStatus.OK, _make_manager(store, skill_manager).export_bundle(workspaces), origin=origin)

    if path.startswith("/api/sessions/"):
        sid = _sub_id(path, "/api/sessions/")
        if not is_valid_session_id(sid):
            return _json_response(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_session_id"}, origin=origin)
        if mock_only:
            from .bounty.mock_fixtures import get_mock_session_detail_payload
            detail = get_mock_session_detail_payload(sid)
        else:
            detail = store.get_session_detail(sid, repo_path=repo_path, agent_lens_home=agent_lens_home, _no_copy=True)
        if detail is None:
            return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found"}, origin=origin)
        return _json_response(HTTPStatus.OK, detail, origin=origin)

    if path == "/api/preview":
        target_path = _q1(query, "path")
        raw_lines = _q1(query, "lines")
        start_line = max(1, _int_or(_q1(query, "startLine") or _q1(query, "offset"), 1) or 1)
        if mock_only:
            from .bounty.mock_fixtures import get_mock_preview_payload
            st, body_obj = get_mock_preview_payload(target_path, max_lines=_int_or(raw_lines, 100) or 100, start_line=start_line)
        else:
            cfg = load_settings(home_dir=store.home_dir)
            st, body_obj = preview_file(target_path, store, max_lines=_int_or(raw_lines, cfg.preview_lines), skill_manager=skill_manager, repo_path=repo_path, agent_lens_home=agent_lens_home, start_line=start_line)
        return _json_response(st, body_obj, origin=origin)

    if path.startswith("/api/"):
        return _json_response(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown_api_endpoint"}, origin=origin)
    return _static_response(path, static_dir=static_dir, origin=origin)


class LensHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self, server_address: Tuple[str, int], store: SessionStore,
        static_dir: Optional[pathlib.Path] = None, skill_manager: Optional[SkillManager] = None,
        repo_path: Optional[pathlib.Path] = None, mock_only: bool = False,
        agent_lens_home: Optional[pathlib.Path] = None,
    ) -> None:
        self.store, self.static_dir, self.skill_manager = store, static_dir, skill_manager
        self.repo_path, self.mock_only, self.agent_lens_home = repo_path, mock_only, agent_lens_home
        self.local_client_token = os.environ.get("BACKREAD_LOCAL_TOKEN", "").strip() or secrets.token_hex(24)
        super().__init__(server_address, LensRequestHandler)


class LensRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15.0
    server: LensHTTPServer

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            self.disable_nagle_algorithm = True

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("AGENT_LENS_VERBOSE"):
            super().log_message(format, *args)

    def _write_dispatched(self, method: str, body: bytes = b"", body_too_large: bool = False) -> None:
        client_ip = str(self.client_address[0]) if self.client_address else ""
        status, headers, resp_body = dispatch_request(
            method=method, raw_path=self.path, store=self.server.store, static_dir=self.server.static_dir,
            origin=self.headers.get("Origin") or "", host=self.headers.get("Host") or "", body=body,
            skill_manager=self.server.skill_manager, body_too_large=body_too_large,
            repo_path=self.server.repo_path, mock_only=self.server.mock_only, agent_lens_home=self.server.agent_lens_home,
            client_address=client_ip,
            local_token=self.headers.get("X-Backread-Local-Token") or "",
            expected_local_token=getattr(self.server, "local_client_token", ""),
            sec_fetch_site=self.headers.get("Sec-Fetch-Site") or "",
        )
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if resp_body:
            self.wfile.write(resp_body)

    def do_OPTIONS(self) -> None:
        self._write_dispatched("OPTIONS")

    def do_GET(self) -> None:
        self._write_dispatched("GET")

    def do_POST(self) -> None:
        length = max(0, _int_or(self.headers.get("Content-Length") or "0", 0) or 0)
        max_bytes = MAX_INSPECT_POST_BODY_BYTES if urlparse(self.path).path == "/api/skills/inspect" else MAX_POST_BODY_BYTES
        if length > max_bytes:
            self._write_dispatched("POST", body_too_large=True)
            return
        self._write_dispatched("POST", body=self.rfile.read(length) if length > 0 else b"")


def create_server(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, static_dir: Optional[pathlib.Path] = DEFAULT_STATIC_DIR,
    store: Optional[SessionStore] = None, skill_manager: Optional[SkillManager] = None,
    repo_path: Optional[pathlib.Path] = None, mock_only: bool = False, agent_lens_home: Optional[pathlib.Path] = None,
) -> LensHTTPServer:
    eff_store = store or SessionStore()
    return LensHTTPServer((host, port), store=eff_store, static_dir=static_dir, skill_manager=_make_manager(eff_store, skill_manager), repo_path=repo_path, mock_only=mock_only, agent_lens_home=agent_lens_home)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Backread local control plane & observability server.")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--mock-only", action="store_true", default=False)
    ap.add_argument("--reload", action="store_true", default=False)
    ap.add_argument("--open-chrome", action="store_true", help="Open this server in Chrome on macOS")
    ap.add_argument("--agent-lens-home", default=None)
    ap.add_argument("--static-dir", default=str(DEFAULT_STATIC_DIR))
    ap.add_argument("--home", default=None)
    ap.add_argument("--code-root", default=None)
    ap.add_argument("--store-dir", default=None)
    ap.add_argument("--backup-root", default=None)
    ap.add_argument("--agents-dir", default=None)
    ap.add_argument("--gemini-dir", "--antigravity-dir", dest="gemini_dir", default=None)
    args = ap.parse_args(argv)

    cfg = load_settings(
        home_dir=pathlib.Path(args.home).expanduser() if args.home else None,
        cli_overrides={"host": args.host, "port": None if args.port == 0 else args.port, "code_root": args.code_root, "store_dir": args.store_dir, "backup_root": args.backup_root},
    )
    agents_p = pathlib.Path(args.agents_dir).expanduser() if args.agents_dir else (cfg.home_dir / ".agents")
    gemini_p = pathlib.Path(args.gemini_dir).expanduser() if args.gemini_dir else (cfg.home_dir / ".gemini")

    repo_p: Optional[pathlib.Path] = None
    if args.repo:
        repo_p = pathlib.Path(args.repo).expanduser() if args.mock_only else resolve_repo_root(args.repo)
    elif not args.mock_only:
        try:
            repo_p = resolve_repo_root(pathlib.Path.cwd())
        except BountyError:
            repo_p = None

    if not os.environ.get("AGENT_LENS_RUNNER_CMD", "").strip():
        default_runner = REPO_ROOT / "scripts" / "bounty_runner.sh"
        if default_runner.is_file():
            os.environ["AGENT_LENS_RUNNER_CMD"] = str(default_runner)

    store = SessionStore(home_dir=cfg.home_dir, code_root=cfg.code_root, global_agents_dir=agents_p, gemini_dir=gemini_p)
    manager = SkillManager(home_dir=cfg.home_dir, code_root=cfg.code_root, global_agents_dir=agents_p, gemini_dir=gemini_p, store_dir=cfg.store_dir, backup_root=cfg.backup_root)
    static_p = pathlib.Path(args.static_dir).expanduser() if args.static_dir else None
    httpd = create_server(
        host=cfg.host, port=0 if args.port == 0 else cfg.port, static_dir=static_p, store=store, skill_manager=manager,
        repo_path=repo_p, mock_only=bool(args.mock_only),
        agent_lens_home=pathlib.Path(args.agent_lens_home).expanduser() if args.agent_lens_home else None,
    )
    actual_host, actual_port = httpd.server_address[:2]
    print(f"[backread] API server listening on http://{actual_host}:{actual_port}", flush=True)
    if args.mock_only:
        print("[backread] mode: mock-only (in-memory read-only fixtures)", flush=True)
    elif repo_p is not None:
        print(f"[backread] bound repo: {repo_p}", flush=True)
    if static_p and static_p.is_dir():
        print(f"[backread] serving static UI from {static_p}", flush=True)

    if args.open_chrome and actual_host == "127.0.0.1" and sys.platform == "darwin":
        import subprocess
        url = f"http://127.0.0.1:{actual_port}/?lang=zh-CN"
        # Only open the port this process owns, after a successful bind.
        try:
            subprocess.run(["/usr/bin/open", "-a", "Google Chrome", url], check=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            print(f"[backread] Open {url} in your browser.", flush=True)
    reload_triggered = [False]
    if args.reload and argv is None:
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
            while not reload_triggered[0]:
                time.sleep(1.0)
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
        httpd.server_close()
    if reload_triggered[0] and argv is None:
        os.execv(sys.executable, [sys.executable, "-m", "lens_data.server", *sys.argv[1:]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
