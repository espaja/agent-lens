"""Manage local skills, rules and hooks with backups."""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import copy
import datetime as dt
import functools
import hashlib
import io
import json
import logging
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlparse
from urllib.request import Request, urlopen

from .agents_registry import detect_agent_capabilities
from .config_scanner import (
    batch_stat_map,
    batch_stat_sigs,
    batch_stats_match,
    direct_config_path,
    discover_projects,
    hook_entries,
    hook_files,
    invalidate_config_scanner_cache,
    iter_skills_from_manifest,
    iter_workspace_skill_subdirs,
    parse_cache_get_many_compat,
    parse_cache_put_many_compat,
    prune_redundant_missing_watched,
    read_text_stat_cached,
    scan_configured_hooks,
)
from .origin import load_official_plugins_index, resolve_rule_origin, resolve_skill_origin
from .schema import (
    AuditFinding,
    WorkspaceNode,
    display_path,
    expand_home_path,
    line_count,
    safe_load_json,
    scrub_sensitive_text,
    slugify_id,
    to_file_url,
    uri_to_path,
)
from .settings import SUBDIR_SKIP_NAMES as _SUBDIR_SKIP_NAMES, LensSettings, display_home_path, load_settings

_LOG = logging.getLogger(__name__)
_ORIG_DETECT_AGENT_CAPS = detect_agent_capabilities

MAX_GITHUB_DEPTH, MAX_SKILL_SCAN_DEPTH, MAX_GITHUB_FILES, MAX_COLLECTION_CANDIDATES = 3, 3, 40, 50
MAX_DOWNLOAD_FILE_BYTES, MAX_ARCHIVE_BYTES, MAX_ARCHIVE_UNCOMPRESSED_BYTES = 5 * 1024 * 1024, 10 * 1024 * 1024, 25 * 1024 * 1024
MAX_RULE_CONTENT_BYTES, UPLOAD_TTL_SECONDS = 512 * 1024, 15 * 60
VALID_AGENTS = ("antigravity", "claude", "codex")
_SKILL_ENTRY_NAMES = ("skill.md", "skill.markdown")
_MARKDOWN_SUFFIXES = (".md", ".markdown")
_GITHUB_SHORTHAND_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(@[A-Za-z0-9_./-]+)?$")
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")
_UPLOAD_TOKEN_RE = re.compile(r"^[a-f0-9]{24,64}$")
_AUTH_URL_ERROR_MSG = (
    "This URL requires authentication or access permissions (HTTP 401/403). "
    "Download or zip the skill as .zip / SKILL.md and drag-and-drop or choose the file to install."
)

_GIT_IGNORE_LOCK = threading.Lock()
_GIT_IGNORE_CACHE: Dict[Tuple[str, str], Tuple[Any, str, str, Dict[str, Any]]] = {}
_GIT_IGNORE_DIRECT_CACHE: Dict[Tuple[str, str, str], Tuple[Tuple[Tuple[str, int, int, int], ...], Dict[str, Any]]] = {}
_MAX_GIT_IGNORE_DIRECT_CACHE = 256
_CONFIG_WRITE_LOCK = threading.Lock()
_MANAGE_INVENTORY_CACHE_LOCK = threading.Lock()
_MANAGE_INVENTORY_CACHE: Dict[Any, Tuple[Tuple[Tuple[str, int, int, int], ...], Dict[str, Any]]] = {}
_ATTACH_META_CACHE: Dict[int, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
_MAX_MANAGE_INVENTORY_CACHE_ENTRIES = 32
_EMPTY_USAGE_RO: Dict[str, Any] = {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}}
_DIR_SHA_CACHE_LOCK = threading.Lock()
_DIR_SHA_CACHE: Dict[str, Tuple[Tuple[Tuple[str, int, int, int], ...], str]] = {}
_MAX_DIR_SHA_CACHE = 512
_CODEX_CATALOG_CACHE_LOCK = threading.Lock()
_CODEX_CATALOG_CACHE: Dict[str, Tuple[Tuple[Tuple[str, int, int, int], ...], List[Dict[str, str]]]] = {}
_MAX_CODEX_CATALOG_CACHE = 16

HttpFetcher = Callable[[str, Dict[str, str]], Tuple[int, bytes, Dict[str, str]]]


def invalidate_manage_inventory_cache() -> None:
    with _MANAGE_INVENTORY_CACHE_LOCK:
        _MANAGE_INVENTORY_CACHE.clear()
        _ATTACH_META_CACHE.clear()
    with _DIR_SHA_CACHE_LOCK:
        _DIR_SHA_CACHE.clear()
    with _CODEX_CATALOG_CACHE_LOCK:
        _CODEX_CATALOG_CACHE.clear()
    invalidate_config_scanner_cache()
    try:
        from .audit import invalidate_audit_cache

        invalidate_audit_cache()
    except ImportError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)


def clear_git_ignore_cache() -> None:
    with _GIT_IGNORE_LOCK:
        _GIT_IGNORE_CACHE.clear()
        _GIT_IGNORE_DIRECT_CACHE.clear()
    invalidate_manage_inventory_cache()


def _inv_paths_sig(paths: Sequence[str], *, home_dir: Optional[pathlib.Path] = None) -> Tuple[Tuple[str, int, int, int], ...]:
    return batch_stat_sigs(paths, home_dir=home_dir)


def _inv_paths_still_match(expected: Tuple[Tuple[str, int, int, int], ...], *, home_dir: Optional[pathlib.Path] = None) -> bool:
    return batch_stats_match(expected, home_dir=home_dir)


def _deserialize_inv_watched(raw: Any) -> Optional[Tuple[Tuple[str, int, int, int], ...]]:
    if not isinstance(raw, list):
        return None
    out: List[Tuple[str, int, int, int]] = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) != 4 or not isinstance(row[0], str):
            return None
        out.append((row[0], int(row[1]), int(row[2]), int(row[3])))
    return tuple(out)


def _stat_sig(path: Optional[pathlib.Path]) -> Optional[Tuple[int, int]]:
    if path is None:
        return None
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def _resolve_local_git_exclude_path(ws_path: pathlib.Path) -> Optional[pathlib.Path]:
    git_entry = ws_path / ".git"
    try:
        if git_entry.is_dir():
            return git_entry / "info" / "exclude"
        if git_entry.is_file() and (txt := git_entry.read_text(encoding="utf-8", errors="replace").strip()).startswith("gitdir:"):
            gd = pathlib.Path(txt.split(":", 1)[1].strip())
            gd = gd if gd.is_absolute() else (ws_path / gd).resolve()
            if (cf := gd / "commondir").is_file():
                cd = pathlib.Path(cf.read_text(encoding="utf-8", errors="replace").strip())
                return (cd if cd.is_absolute() else (gd / cd).resolve()) / "info" / "exclude"
            return gd / "info" / "exclude"
    except OSError:
        return None
    return None


def _atomic_write_text(target: pathlib.Path, text: str, *, prefix: str = ".lens-tmp-", mode: Optional[int] = None, copy_mode_from: Optional[pathlib.Path] = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if mode is not None:
            os.chmod(tmp_name, mode)
        elif copy_mode_from is not None and copy_mode_from.is_file():
            shutil.copymode(str(copy_mode_from), tmp_name)
        os.replace(tmp_name, str(target))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        raise


def _utc_now() -> str:
    return dt.datetime.now(tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_slug(raw: str, fallback: str = "skill") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")
    return fallback if (not cleaned or cleaned in (".", "..")) else cleaned[:64]


def compute_dir_sha256(dir_path: pathlib.Path) -> str:
    root_real = os.path.realpath(str(dir_path))
    if not os.path.isdir(root_real):
        return ""
    with _DIR_SHA_CACHE_LOCK:
        hit = _DIR_SHA_CACHE.get(root_real)
    if hit is not None and batch_stats_match(hit[0]):
        return hit[1]

    hasher = hashlib.sha256()
    entries: List[Tuple[str, str]] = []
    watched: List[Tuple[str, int, int, int]] = []
    _stat = os.stat
    for dp, dns, fns in os.walk(root_real):
        dns[:] = sorted(d for d in dns if not d.startswith(".") and d not in _SUBDIR_SKIP_NAMES)
        try:
            st_d = _stat(dp)
            watched.append((dp, int(st_d.st_mtime_ns), int(st_d.st_size), int(st_d.st_mode)))
        except OSError:
            watched.append((dp, 0, 0, 0))
        rel_dir = os.path.relpath(dp, root_real)
        for fn in sorted(fns):
            if fn.startswith(".") or fn == ".agent-lens-source.json":
                continue
            full_f = os.path.join(dp, fn)
            rel_posix = fn if rel_dir == "." else pathlib.PurePosixPath(rel_dir.replace(os.sep, "/"), fn).as_posix()
            entries.append((rel_posix, full_f))
    for rel_posix, full_f in sorted(entries, key=lambda it: it[0]):
        try:
            st_f = _stat(full_f)
            watched.append((full_f, int(st_f.st_mtime_ns), int(st_f.st_size), int(st_f.st_mode)))
            data = pathlib.Path(full_f).read_bytes()
        except OSError:
            continue
        hasher.update(rel_posix.encode("utf-8") + b"\x00" + str(len(data)).encode("ascii") + b"\x00" + data + b"\x00")
    digest = hasher.hexdigest()
    with _DIR_SHA_CACHE_LOCK:
        if len(_DIR_SHA_CACHE) >= _MAX_DIR_SHA_CACHE:
            _DIR_SHA_CACHE.clear()
        _DIR_SHA_CACHE[root_real] = (tuple(watched), digest)
    return digest


def _default_http_fetcher(url: str, headers: Dict[str, str], timeout: int = 15) -> Tuple[int, bytes, Dict[str, str]]:
    last_err: Optional[Exception] = None
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers=headers), timeout=timeout) as resp:
                return int(getattr(resp, "status", 200)), resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except HTTPError as err:
            try:
                body = err.read()
            except OSError:
                body = b""
            return int(err.code), body, {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}
        except (URLError, OSError) as err:
            last_err = err
            if attempt < 2:
                time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"Network request failed: {getattr(last_err, 'reason', last_err)}") from last_err


def _is_skill_entry_filename(name: str) -> bool:
    return (name or "").strip().lower() in _SKILL_ENTRY_NAMES


def _is_markdown_filename(name: str) -> bool:
    return (name or "").strip().lower().endswith(_MARKDOWN_SUFFIXES)


def _find_skill_entry_in_dir(dir_path: pathlib.Path) -> Optional[pathlib.Path]:
    for exact in ("SKILL.md", "SKILL.markdown"):
        if (p := dir_path / exact).is_file():
            return p
    found_md: Optional[pathlib.Path] = None
    try:
        for e in sorted(dir_path.iterdir(), key=lambda p: p.name):
            if e.is_file():
                low = e.name.lower()
                if low == "skill.md":
                    return e
                if low == "skill.markdown" and found_md is None:
                    found_md = e
    except OSError:
        return None
    return found_md


def _parse_skill_metadata(text: str, fallback_name: str) -> Tuple[str, str, str]:
    lines = text.splitlines()
    fm_lines, body_lines = [], lines
    if lines and lines[0].strip() == "---":
        if (end := next((i for i in range(1, min(len(lines), 80)) if lines[i].strip() == "---"), None)) is not None:
            fm_lines, body_lines = lines[1:end], lines[end + 1 :]
    fm_name, desc = "", ""
    for idx, ln in enumerate(fm_lines):
        if not fm_name and (mn := re.match(r"^name:\s*(.+)$", ln)):
            fm_name = mn.group(1).strip().strip("'\"")[:80]
        elif not desc and (md := re.match(r"^description:\s*(.*)$", ln)):
            val = md.group(1).strip()
            if val in (">-", ">", "|-", "|", ""):
                parts = []
                for sub in fm_lines[idx + 1 :]:
                    if sub and not sub[0].isspace():
                        break
                    if sub.strip():
                        parts.append(sub.strip())
                desc = " ".join(parts).strip()[:160]
            else:
                desc = val.strip("'\"")[:160]
    heading, first_body, in_fence = "", "", False
    for raw_ln in body_lines[:80]:
        s = raw_ln.strip()
        if s.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or not s or s in ("---", "***", "___") or s.startswith("<!--"):
            continue
        if (mh := re.match(r"^#{1,6}\s+(.+)$", s)):
            if not heading:
                heading = mh.group(1).strip().rstrip("#").strip()[:80]
        elif not first_body and (cl := re.sub(r"^[-*+]\s+", "", s).strip()):
            first_body = cl[:160]
        if heading and first_body:
            break
    return fm_name, (fm_name or heading or fallback_name), (desc or first_body or "On-demand workflow and script skill package")


def _codex_skill_catalog(home: pathlib.Path, *, watched_out: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """Keep host-owned files separate from managed mounts and estimated usage."""
    home_key = str(home)
    with _CODEX_CATALOG_CACHE_LOCK:
        hit = _CODEX_CATALOG_CACHE.get(home_key)
    if hit is not None and batch_stats_match(hit[0], home_dir=home):
        if watched_out is not None:
            watched_out.extend(t[0] for t in hit[0])
        return [dict(item) for item in hit[1]]

    catalog: List[Dict[str, str]] = []
    watched: List[str] = [str(home / ".codex" / "skills" / ".system"), str(home / ".codex" / "plugins" / "cache")]
    found_paths: List[Tuple[str, pathlib.Path]] = []

    sys_root = home / ".codex" / "skills" / ".system"
    try:
        with os.scandir(str(sys_root)) as it:
            sys_entries = sorted(it, key=lambda e: e.name)
        for ent in sys_entries:
            if ent.name.startswith("."):
                continue
            sk = os.path.join(ent.path, "SKILL.md")
            watched.append(ent.path)
            if os.path.isfile(sk):
                watched.append(sk)
                found_paths.append(("system", pathlib.Path(sk)))
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    cache_root = home / ".codex" / "plugins" / "cache"
    try:
        with os.scandir(str(cache_root)) as it1:
            lvl1 = sorted(it1, key=lambda e: e.name)
        for e1 in lvl1:
            if e1.name.startswith("."):
                continue
            watched.append(e1.path)
            try:
                with os.scandir(e1.path) as it2:
                    lvl2 = sorted(it2, key=lambda e: e.name)
            except OSError:
                continue
            for e2 in lvl2:
                if e2.name.startswith("."):
                    continue
                watched.append(e2.path)
                try:
                    with os.scandir(e2.path) as it3:
                        lvl3 = sorted(it3, key=lambda e: e.name)
                except OSError:
                    continue
                for e3 in lvl3:
                    if e3.name.startswith("."):
                        continue
                    watched.append(e3.path)
                    sk_root = os.path.join(e3.path, "skills")
                    watched.append(sk_root)
                    try:
                        with os.scandir(sk_root) as it4:
                            lvl4 = sorted(it4, key=lambda e: e.name)
                    except OSError:
                        continue
                    for e4 in lvl4:
                        if e4.name.startswith("."):
                            continue
                        watched.append(e4.path)
                        sk = os.path.join(e4.path, "SKILL.md")
                        if os.path.isfile(sk):
                            watched.append(sk)
                            found_paths.append(("cache", pathlib.Path(sk)))
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    home_real_str = os.path.realpath(str(home))
    home_str = str(home)
    home_prefix = home_str.rstrip(os.sep) + os.sep
    for kind, path in found_paths:
        try:
            p_str = str(path)
            if p_str.startswith(home_prefix):
                rel_p = p_str[len(home_prefix) :]
                if os.path.realpath(p_str) != os.path.join(home_real_str, rel_p):
                    continue
            elif not direct_config_path(path, home):
                continue
            with open(p_str, "r", encoding="utf-8", errors="replace") as stream:
                header = stream.read(8192)
        except OSError:
            continue
        _, name, desc = _parse_skill_metadata(header, path.parent.name)
        catalog.append({
            "name": scrub_sensitive_text(name),
            "description": scrub_sensitive_text(desc),
            "kind": kind,
            "plugin": path.parents[3].name if kind == "cache" else "",
            "version": path.parents[2].name if kind == "cache" else "",
            "path": display_home_path(path, home),
        })

    # Keep watched set lean: roots + distinct skills/ parent dirs + SKILL.md files
    parent_skill_roots = list(dict.fromkeys(str(p.parents[1]) for _, p in found_paths if len(p.parents) > 1))
    lean_watched = [
        str(home / ".codex" / "skills" / ".system"),
        str(home / ".codex" / "plugins" / "cache"),
        *parent_skill_roots,
        *(str(p) for _, p in found_paths),
    ]
    dedup_w = list(dict.fromkeys(lean_watched))
    w_sig = prune_redundant_missing_watched(batch_stat_sigs(dedup_w, home_dir=home))
    with _CODEX_CATALOG_CACHE_LOCK:
        if len(_CODEX_CATALOG_CACHE) >= _MAX_CODEX_CATALOG_CACHE:
            _CODEX_CATALOG_CACHE.clear()
        _CODEX_CATALOG_CACHE[home_key] = (w_sig, [dict(item) for item in catalog])
    if watched_out is not None:
        watched_out.extend(t[0] for t in w_sig)
    return catalog


def _derive_standalone_slug(fm_name: str, filename: str = "", parent_segment: str = "", fallback: str = "skill") -> str:
    for cand_raw in (fm_name, (pathlib.PurePosixPath(filename).stem if filename and pathlib.PurePosixPath(filename).stem.lower() != "skill" else ""), (parent_segment if parent_segment not in (".", "..", "/") else "")):
        if cand_raw and (cand := safe_slug(cand_raw, fallback="")):
            return cand
    return fallback


def _normalize_skill_entry_in_files(files: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], bool]:
    if any(f.get("path") == "SKILL.md" for f in files):
        return files, False
    target_idx, was_md = None, False
    for idx, f in enumerate(files):
        p = str(f.get("path") or "")
        if "/" in p:
            continue
        if p.lower() == "skill.md":
            target_idx, was_md = idx, False
            break
        if p.lower() == "skill.markdown" and target_idx is None:
            target_idx, was_md = idx, True
    if target_idx is None:
        return files, False
    out = [dict(f) for f in files]
    out[target_idx]["origPath"], out[target_idx]["path"] = out[target_idx].get("path", ""), "SKILL.md"
    return out, was_md


def _discover_skill_subpaths_from_paths(rel_paths: Sequence[str], max_depth: int = MAX_SKILL_SCAN_DEPTH) -> Tuple[bool, List[str]]:
    if any("/" not in p and _is_skill_entry_filename(p) for p in rel_paths):
        return True, []
    found = {"/".join(parts[:-1]) for p in rel_paths if len(parts := [s for s in p.strip("/").split("/") if s]) >= 2 and 1 <= len(parts) - 1 <= max_depth and _is_skill_entry_filename(parts[-1])}
    kept: List[str] = []
    for cand in sorted(found, key=lambda s: (s.count("/"), s)):
        if not any(cand.startswith(parent + "/") for parent in kept):
            kept.append(cand)
    return False, sorted(kept)


def _read_zip_safely(zip_bytes: bytes) -> Tuple[Dict[str, bytes], str]:
    if len(zip_bytes) > MAX_ARCHIVE_BYTES:
        raise ValueError("Archive exceeds the 10 MB safety limit. Please trim and retry.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid or corrupted archive. Please provide a valid .zip file.") from exc
    with zf:
        valid_infos, header_total = [], 0
        for info in zf.infolist():
            rn = (info.filename or "").replace("\\", "/")
            if "\x00" in rn or rn.startswith("/") or re.match(r"^[A-Za-z]:", rn):
                raise ValueError(f"Archive contains unsafe absolute path entry: {info.filename}")
            parts = [p for p in rn.split("/") if p]
            if any(p in (".", "..") for p in parts):
                raise ValueError(f"Archive contains unsafe path traversal entry: {info.filename}")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"Archive contains symlink entry, rejected by security policy: {info.filename}")
            if info.is_dir() or rn.endswith("/") or not parts or any(p in ("__MACOSX", ".DS_Store") or p.startswith(".") or p in _SUBDIR_SKIP_NAMES for p in parts):
                continue
            if info.file_size > MAX_DOWNLOAD_FILE_BYTES:
                raise ValueError(f"Archive entry exceeds 5 MB safety limit: {rn}")
            header_total += int(info.file_size or 0)
            if header_total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                raise ValueError("Uncompressed archive total size exceeds 25 MB safety limit.")
            valid_infos.append((parts, info))
        if not valid_infos:
            raise ValueError("No usable files found in archive.")
        wrapper = ""
        if len(fsegs := {p[0] for p, _ in valid_infos}) == 1 and all(len(p) >= 2 for p, _ in valid_infos):
            wrapper = next(iter(fsegs))
            valid_infos = [(p[1:], info) for p, info in valid_infos]
        extracted, actual_total = {}, 0
        for parts, info in valid_infos:
            rel_posix = "/".join(parts)
            with zf.open(info, "r") as fh:
                chunk = fh.read(MAX_DOWNLOAD_FILE_BYTES + 1)
            if len(chunk) > MAX_DOWNLOAD_FILE_BYTES:
                raise ValueError(f"Archive entry exceeds 5 MB safety limit: {rel_posix}")
            actual_total += len(chunk)
            if actual_total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                raise ValueError("Uncompressed archive total size exceeds 25 MB safety limit.")
            extracted[rel_posix] = chunk
        return extracted, wrapper


def _excerpt_from_text(text: str, max_lines: int = 80, max_chars: int = 6000) -> str:
    out = "\n".join(text.splitlines()[:max_lines])
    return (out[:max_chars].rstrip() + "...") if len(out) > max_chars else out


def _line_count_text(text: str) -> int:
    return (text.count("\n") + (0 if text.endswith("\n") else 1)) if text else 0


def parse_skill_source(raw: str, home_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    s = (raw or "").strip()
    if not s:
        raise ValueError("Enter a GitHub URL, owner/repo, direct URL (.md/.markdown/.zip), or local path.")
    low = s.lower()
    if _URI_SCHEME_RE.match(s) and not low.startswith(("http://", "https://")):
        raise ValueError("Unsupported URL scheme. Use a public http(s):// URL or a local path.")
    if low.startswith(("http://", "https://")):
        parsed = urlparse(s)
        host, upath = (parsed.hostname or "").lower(), parsed.path or ""
        if upath.lower().endswith(".zip"):
            fn = pathlib.PurePosixPath(unquote(upath)).name or "skill.zip"
            return {"kind": "url", "urlType": "zip", "url": s, "filename": fn, "normalizedSource": s, "suggestedSlug": safe_slug(pathlib.PurePosixPath(fn).stem)}
        if host in ("github.com", "www.github.com"):
            parts = [unquote(p) for p in upath.strip("/").split("/") if p]
            if len(parts) < 2:
                raise ValueError("Incomplete GitHub URL; expected owner/repo.")
            owner, repo = parts[0], (parts[1][:-4] if parts[1].endswith(".git") else parts[1])
            ref, subpath = "", ""
            if len(parts) >= 4 and parts[2] in ("tree", "blob"):
                ref, rest = parts[3], parts[4:]
                if parts[2] == "blob" and rest and _is_skill_entry_filename(rest[-1]):
                    rest = rest[:-1]
                subpath = "/".join(rest)
            elif len(parts) != 2:
                raise ValueError("Unrecognized GitHub path. Use a repository URL, /tree/<branch>/<dir>, or /blob/<branch>/<dir>/SKILL.md.")
            if ".." in subpath.split("/"):
                raise ValueError("Invalid relative path segment.")
            norm = f"https://github.com/{owner}/{repo}/tree/{ref or 'main'}/{subpath}" if subpath else (f"https://github.com/{owner}/{repo}/tree/{ref}" if ref else f"https://github.com/{owner}/{repo}")
            return {"kind": "github", "owner": owner, "repo": repo, "ref": ref, "subpath": subpath, "normalizedSource": norm, "suggestedSlug": safe_slug(subpath.split("/")[-1] if subpath else repo)}
        if upath.lower().endswith(_MARKDOWN_SUFFIXES):
            pp = pathlib.PurePosixPath(unquote(upath))
            pseg = pp.parent.name if pp.parent and pp.parent.name not in ("", "/") else ""
            return {"kind": "url", "urlType": "markdown", "url": s, "filename": pp.name, "parentSegment": pseg, "normalizedSource": s, "suggestedSlug": safe_slug(pp.stem if pp.stem.lower() != "skill" else pseg)}
        raise ValueError("Unsupported URL format. Use a GitHub repo URL or a public direct .md / .markdown / .zip URL.")

    home = (home_dir or pathlib.Path.home()).expanduser()
    lp = expand_home_path(s, home)
    if lp.exists():
        if lp.is_file():
            if lp.suffix.lower() == ".zip":
                return {"kind": "local", "localKind": "zip", "localPath": lp, "filename": lp.name, "normalizedSource": str(lp), "suggestedSlug": safe_slug(lp.stem)}
            if _is_skill_entry_filename(lp.name):
                return {"kind": "local", "localKind": "dir", "localPath": lp.parent, "normalizedSource": str(lp.parent), "suggestedSlug": safe_slug(lp.parent.name)}
            if _is_markdown_filename(lp.name):
                pseg = lp.parent.name if lp.parent else ""
                return {"kind": "local", "localKind": "markdown", "localPath": lp, "filename": lp.name, "parentSegment": pseg, "normalizedSource": str(lp), "suggestedSlug": safe_slug(lp.stem, fallback=safe_slug(pseg))}
            raise ValueError(f"Unsupported local file format: {lp.name}. Provide a skill directory, .zip archive, or .md / .markdown file.")
        if lp.is_dir():
            return {"kind": "local", "localKind": "dir", "localPath": lp, "normalizedSource": str(lp), "suggestedSlug": safe_slug(lp.name)}

    if not (s.startswith(("/", "~/", "./", "../")) or s in ("~", ".", "..")) and _GITHUB_SHORTHAND_RE.match(s):
        owner_repo, ref = s.split("@", 1) if "@" in s else (s, "")
        owner, repo_raw = owner_repo.split("/", 1)
        if owner not in (".", "..") and repo_raw not in (".", "..") and (not ref or (".." not in ref.split("/") and not ref.startswith("/") and not ref.endswith("/"))):
            repo = repo_raw[:-4] if repo_raw.endswith(".git") else repo_raw
            norm = f"https://github.com/{owner}/{repo}/tree/{ref}" if ref else f"https://github.com/{owner}/{repo}"
            return {"kind": "github", "owner": owner, "repo": repo, "ref": ref, "subpath": "", "normalizedSource": norm, "suggestedSlug": safe_slug(repo)}

    raise ValueError(f"Local path not found: {s}. Paste a GitHub URL, owner/repo, direct URL (.md/.markdown/.zip), local path, or upload/drop a file.")


def _is_within(target_real: str, root_real: str) -> bool:
    norm = root_real.rstrip(os.sep)
    return target_real == norm or target_real.startswith(norm + os.sep)


def _ensure_parent_skills_dir(parent_dir: pathlib.Path) -> None:
    if parent_dir.is_symlink() and not parent_dir.exists():
        parent_dir.unlink()
    parent_dir.mkdir(parents=True, exist_ok=True)


def _is_bridged_dir(claude_sk: pathlib.Path, agents_sk: pathlib.Path) -> bool:
    try:
        return claude_sk.is_symlink() and os.path.realpath(str(claude_sk)) == os.path.realpath(str(agents_sk))
    except OSError:
        return False


def _validate_clean_rel_dir(ws_path: pathlib.Path, rel_dir: str) -> pathlib.Path:
    raw = (rel_dir or "").strip().strip("/")
    if not raw or "\x00" in raw or raw.startswith("/"):
        raise ValueError(f"Invalid subdirectory path: {rel_dir}")
    parts = pathlib.PurePosixPath(raw).parts
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Subdirectory path traversal is not allowed: {rel_dir}")
    ws_real = os.path.realpath(str(ws_path))
    target = ws_path.joinpath(*parts)
    if not _is_within(os.path.realpath(str(target)), ws_real) or os.path.realpath(str(target)) == ws_real:
        raise ValueError(f"Subdirectory escapes workspace boundary: {rel_dir}")
    if not target.is_dir():
        raise ValueError(f"Subdirectory does not exist in workspace: {rel_dir}")
    return target


def _safe_rel_path(rel_path: str) -> pathlib.PurePosixPath:
    p = pathlib.PurePosixPath(rel_path)
    if p.is_absolute() or any(part in ("", ".", "..") for part in p.parts):
        raise ValueError(f"Unsafe relative file path: {rel_path}")
    return p


_GIT_ENV_OVERRIDE_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
)
_GIT_SECTION_RE = re.compile(r"^\[\s*([^\s\"'\]]+)(?:\s+\"([^\"]*)\")?\s*\]$")
_GIT_KV_RE = re.compile(r"^([A-Za-z0-9-]+)\s*=\s*(.*)$")


def _git_env_sig() -> str:
    parts = [
        f"{k}={os.environ.get(k, '')}"
        for k in ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_NOSYSTEM", *_GIT_ENV_OVERRIDE_KEYS)
    ]
    return "|".join(parts)


def _parse_git_bool(raw: str) -> Optional[bool]:
    low = raw.strip().strip('"').lower()
    if low in ("true", "yes", "on", "1"):
        return True
    if low in ("false", "no", "off", "0", ""):
        return False
    return None


def _parse_git_config_file(
    cfg_path: pathlib.Path,
    *,
    git_home: Optional[pathlib.Path] = None,
    watched_out: Optional[List[str]] = None,
    _depth: int = 0,
    _seen: Optional[Set[str]] = None,
) -> Tuple[bool, Optional[str], Optional[bool], bool, bool]:
    """Strictly read-only parse of a gitconfig file (with safe `[include]` / `[includeIf]` inspection).

    Returns `(ambiguous, excludesfile_raw_or_None, ignorecase_or_None, has_bare_true, has_worktree)`.
    """
    if _depth > 4:
        return True, None, None, False, False
    seen = _seen if _seen is not None else set()
    p_str = str(cfg_path)
    if watched_out is not None:
        watched_out.append(p_str)
    try:
        if not cfg_path.is_file():
            return False, None, None, False, False
        real_p = os.path.realpath(p_str)
        if real_p in seen:
            return False, None, None, False, False
        seen = seen | {real_p}
        raw = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, None, None, False, False

    eff_home = git_home or pathlib.Path(os.environ.get("HOME") or str(pathlib.Path.home())).expanduser()
    section = ""
    excludesfile: Optional[str] = None
    ignorecase: Optional[bool] = None
    bare_true = False
    has_worktree = False
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ";")):
            continue
        if (ms := _GIT_SECTION_RE.match(s)):
            section = ms.group(1).lower()
            continue
        if section not in ("core", "include", "includeif"):
            continue
        if "#" in s or ";" in s:
            if '"' not in s:
                s = re.split(r"[#;]", s, maxsplit=1)[0].strip()
        if not (mkv := _GIT_KV_RE.match(s)):
            continue
        key = mkv.group(1).lower()
        val = mkv.group(2).strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]

        if section in ("include", "includeif") and key == "path" and val:
            inc_p = expand_home_path(val, eff_home)
            if not inc_p.is_absolute():
                inc_p = (cfg_path.parent / inc_p).resolve()
            inc_amb, inc_ex, inc_ic, inc_bare, inc_wt = _parse_git_config_file(
                inc_p,
                git_home=eff_home,
                watched_out=watched_out,
                _depth=_depth + 1,
                _seen=seen,
            )
            if inc_amb:
                return True, None, None, False, False
            if section == "include":
                if inc_ex is not None:
                    excludesfile = inc_ex
                if inc_ic is not None:
                    ignorecase = inc_ic
                if inc_bare:
                    bare_true = True
                if inc_wt:
                    has_worktree = True
            else:
                # For conditional [includeIf], if the target file sets NO core ignore/repo keys
                # (e.g. only [user] name/email), it cannot affect gitignore evaluation regardless
                # of whether the condition matches! Otherwise fall back to git.
                if inc_ex is not None or inc_ic is not None or inc_bare or inc_wt:
                    return True, None, None, False, False
            continue

        if section != "core":
            continue
        if key == "excludesfile":
            excludesfile = val
        elif key == "ignorecase":
            bval = _parse_git_bool(val)
            if bval is None:
                return True, None, None, False, False
            ignorecase = bval
        elif key == "bare":
            bval = _parse_git_bool(val)
            if bval is None:
                return True, None, None, False, False
            bare_true = bval
        elif key == "worktree":
            if val:
                has_worktree = True
    return False, excludesfile, ignorecase, bare_true, has_worktree


def _read_global_git_ignore_config() -> Tuple[bool, Optional[pathlib.Path], Optional[bool], List[str]]:
    """Read system/XDG/user gitconfig to resolve global excludesfile & ignorecase without subprocesses."""
    for key in _GIT_ENV_OVERRIDE_KEYS:
        if os.environ.get(key):
            return True, None, None, []
    git_home = pathlib.Path(os.environ.get("HOME") or str(pathlib.Path.home())).expanduser()
    xdg_cfg = pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or str(git_home / ".config")).expanduser()
    cfg_files: List[pathlib.Path] = []
    if not os.environ.get("GIT_CONFIG_NOSYSTEM"):
        cfg_files.append(pathlib.Path("/etc/gitconfig"))
    cfg_files.extend([xdg_cfg / "git" / "config", git_home / ".gitconfig"])

    watched: List[str] = []
    excl_raw: Optional[str] = None
    ignorecase: Optional[bool] = None
    for cf in cfg_files:
        amb, ex, ic, _, _ = _parse_git_config_file(cf, git_home=git_home, watched_out=watched)
        if amb:
            return True, None, None, watched
        if ex is not None:
            excl_raw = ex
        if ic is not None:
            ignorecase = ic

    excl_path: Optional[pathlib.Path]
    if excl_raw is None:
        excl_path = xdg_cfg / "git" / "ignore"
    elif excl_raw == "":
        excl_path = None
    else:
        excl_path = expand_home_path(excl_raw, git_home)
    if excl_path is not None:
        watched.append(str(excl_path))
    return False, excl_path, ignorecase, list(dict.fromkeys(watched))


def _locate_git_repo_direct(ws_real: pathlib.Path) -> Tuple[str, Optional[pathlib.Path], Optional[pathlib.Path], Optional[pathlib.Path], List[str]]:
    """Walk upward from `ws_real` to find enclosing git repository without spawning git.

    Returns `(status, toplevel, git_dir, common_dir, watched_paths)` where status is
    `"repo"`, `"not_repo"`, or `"ambiguous"`.
    """
    if ".git" in ws_real.parts:
        return "ambiguous", None, None, None, []
    watched: List[str] = []
    cur = ws_real
    while True:
        git_entry = cur / ".git"
        watched.append(str(git_entry))
        try:
            if git_entry.is_dir():
                head = git_entry / "HEAD"
                if head.is_file():
                    return "repo", cur, git_entry, git_entry, watched
                return "ambiguous", None, None, None, watched
            if git_entry.is_file():
                txt = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                if not txt.startswith("gitdir:"):
                    return "ambiguous", None, None, None, watched
                gd_raw = pathlib.Path(txt.split(":", 1)[1].strip())
                gd = gd_raw if gd_raw.is_absolute() else (cur / gd_raw).resolve()
                head = gd / "HEAD"
                watched.append(str(gd))
                if not head.is_file():
                    return "ambiguous", None, None, None, watched
                common = gd
                cf = gd / "commondir"
                watched.append(str(cf))
                if cf.is_file():
                    cd_raw = pathlib.Path(cf.read_text(encoding="utf-8", errors="replace").strip())
                    common = cd_raw if cd_raw.is_absolute() else (gd / cd_raw).resolve()
                    watched.append(str(common))
                return "repo", cur, gd, common, watched
        except OSError:
            return "ambiguous", None, None, None, watched
        if cur == cur.parent:
            break
        cur = cur.parent
    return "not_repo", None, None, None, watched


@functools.lru_cache(maxsize=512)
def _compile_gitignore_glob(pat: str, ignorecase: bool) -> Optional[re.Pattern[str]]:
    """Compile a gitignore glob (including standard `**/`, `/**`, `/**/`) into a strict regex, or None if ambiguous."""
    out: List[str] = ["^"]
    i, n = 0, len(pat)
    while i < n:
        if pat.startswith("**", i):
            prev_ok = (i == 0) or (pat[i - 1] == "/")
            next_i = i + 2
            next_ok = (next_i == n) or (pat[next_i] == "/")
            if not (prev_ok and next_ok):
                return None
            if i == 0 and next_i < n and pat[next_i] == "/":
                out.append("(?:.+/)?")
                i = next_i + 1
            elif next_i == n:
                out.append(".*")
                i = next_i
            elif i > 0 and pat[i - 1] == "/" and next_i < n and pat[next_i] == "/":
                # Replace the preceding escaped '/' with '(?:/|/.+/)'
                if out and out[-1] == re.escape("/"):
                    out[-1] = "(?:/|/.+/)"
                else:
                    return None
                i = next_i + 1
            else:
                return None
            continue
        ch = pat[i]
        if ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                if pat[j] in ("/", "\\") or (pat[j] == "[" and j + 1 < n and pat[j + 1] in (":", ".", "=")):
                    return None
                j += 1
            if j >= n:
                return None
            body = pat[i + 1 : j]
            if body.startswith("!"):
                body = "^" + body[1:]
            if body.startswith("^"):
                out.append(f"(?!/)([{body}])")
            else:
                out.append(f"[{body}]")
            i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    try:
        return re.compile("".join(out), re.IGNORECASE if ignorecase else 0)
    except re.error:
        return None


def _eval_gitignore_for_agents_probe(
    ignore_files: Sequence[Tuple[pathlib.Path, Tuple[str, ...]]],
    probe_parts: Tuple[str, ...],
    ignorecase: bool,
) -> Optional[bool]:
    """Conservatively evaluate whether `probe_parts` is ignored by `ignore_files`.

    Returns `True` (definitely ignored), `False` (definitely not ignored), or `None`
    (ambiguous/complex pattern -> caller must fall back to `git check-ignore`).
    """
    matched_positive = False
    saw_negation = False

    for ig_path, scope_parts in ignore_files:
        try:
            with open(str(ig_path), "r", encoding="utf-8", errors="replace") as fh:
                raw_text = fh.read()
        except FileNotFoundError:
            continue
        except IsADirectoryError:
            continue
        except OSError:
            return None

        sub_parts = probe_parts[len(scope_parts) :]
        if not sub_parts:
            continue
        prefixes: List[Tuple[str, bool]] = [
            ("/".join(sub_parts[:k]), k < len(sub_parts))
            for k in range(1, len(sub_parts) + 1)
        ]
        segments: List[Tuple[str, bool]] = [
            (seg, idx < len(sub_parts) - 1)
            for idx, seg in enumerate(sub_parts)
        ]

        prefixes_low: List[Tuple[str, bool]] = [(c.lower(), d) for c, d in prefixes]
        segments_low: List[Tuple[str, bool]] = [(s.lower(), d) for s, d in segments]

        for raw_line in raw_text.splitlines():
            if not raw_line:
                continue
            if raw_line.startswith("#"):
                continue
            if "\\" in raw_line:
                return None
            line = raw_line.rstrip(" ")
            if not line:
                continue
            if line.startswith("!"):
                saw_negation = True
                continue
            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")
                if not line:
                    continue

            anchored = "/" in line
            if line.startswith("/"):
                anchored = True
                line = line.lstrip("/")
                if not line:
                    continue

            # Fast path 1: literal pattern (no *, ?, [) — avoids regex compile/match completely
            if "*" not in line and "?" not in line and "[" not in line:
                if ignorecase:
                    l_low = line.lower()
                    target_list = prefixes_low if anchored else segments_low
                    for cand, is_dir in target_list:
                        if dir_only and not is_dir:
                            continue
                        if cand == l_low:
                            matched_positive = True
                            break
                else:
                    target_list = prefixes if anchored else segments
                    for cand, is_dir in target_list:
                        if dir_only and not is_dir:
                            continue
                        if cand == line:
                            matched_positive = True
                            break
                continue

            # Fast path 2: simple unanchored suffix glob `*.ext` (e.g., *.pyc, *.tmp, *.swp, *.md)
            if not anchored and line.startswith("*.") and "*" not in line[2:] and "?" not in line[2:] and "[" not in line[2:]:
                sfx = line[1:].lower() if ignorecase else line[1:]
                target_list = segments_low if ignorecase else segments
                for seg, is_dir in target_list:
                    if dir_only and not is_dir:
                        continue
                    if seg.endswith(sfx):
                        matched_positive = True
                        break
                continue

            rx = _compile_gitignore_glob(line, ignorecase)
            if rx is None:
                return None

            if anchored:
                for cand, is_dir in prefixes:
                    if dir_only and not is_dir:
                        continue
                    if rx.match(cand):
                        matched_positive = True
                        break
            else:
                for seg, is_dir in segments:
                    if dir_only and not is_dir:
                        continue
                    if rx.match(seg):
                        matched_positive = True
                        break

    if matched_positive and saw_negation:
        return None
    return matched_positive


def _git_ignore_direct_eval(
    ws_path: pathlib.Path,
    home_dir: pathlib.Path,
    global_cfg: Tuple[bool, Optional[pathlib.Path], Optional[bool], List[str]],
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Direct strictly read-only gitignore inspection. Returns `(result_or_None_if_ambiguous, watched_paths)`."""
    default_res = {"isGitRepo": False, "agentsIgnored": True, "gitExcludePath": ""}
    g_amb, g_excl, g_ic, g_watched = global_cfg
    if g_amb:
        return None, list(g_watched)

    ws_real = pathlib.Path(os.path.realpath(str(ws_path)))
    status, toplevel, git_dir, common_dir, loc_watched = _locate_git_repo_direct(ws_real)
    watched: List[str] = [*g_watched, *loc_watched]
    if status == "ambiguous":
        return None, watched
    if status == "not_repo" or toplevel is None or git_dir is None or common_dir is None:
        return default_res, watched

    # Check symlinks along .agents / .agents/skills (conservative fallback)
    ag_dir = ws_real / ".agents"
    ag_sk = ag_dir / "skills"
    watched.extend([str(ag_dir), str(ag_sk)])
    try:
        if ag_dir.is_symlink() or ag_sk.is_symlink():
            return None, watched
    except OSError:
        return None, watched

    # Parse repo config (common_dir/config + git_dir/config.worktree)
    repo_cfgs = [common_dir / "config"]
    if git_dir != common_dir:
        repo_cfgs.append(git_dir / "config.worktree")
    excl_path_global = g_excl
    ignorecase = g_ic
    git_home = pathlib.Path(os.environ.get("HOME") or str(pathlib.Path.home())).expanduser()
    for rcf in repo_cfgs:
        amb, r_ex, r_ic, r_bare, r_wt = _parse_git_config_file(rcf, git_home=git_home, watched_out=watched)
        if amb or r_bare or r_wt:
            return None, watched
        if r_ex is not None:
            excl_path_global = expand_home_path(r_ex, git_home) if r_ex else None
            if excl_path_global is not None:
                watched.append(str(excl_path_global))
        if r_ic is not None:
            ignorecase = r_ic

    # Default ignorecase to False when unset (git init on macOS writes ignorecase = true explicitly)
    eff_ignorecase = bool(ignorecase) if ignorecase is not None else False
    exclude_path = common_dir / "info" / "exclude"
    watched.append(str(exclude_path))

    try:
        rel_obj = ws_real.relative_to(toplevel)
        rel_parts = tuple(rel_obj.parts)
    except ValueError:
        return None, watched
    probe_parts = rel_parts + (".agents", "skills", "__agent_lens_probe__", "SKILL.md")

    ignore_files: List[Tuple[pathlib.Path, Tuple[str, ...]]] = []
    if excl_path_global is not None:
        ignore_files.append((excl_path_global, ()))
    ignore_files.append((exclude_path, ()))

    cur_dir = toplevel
    cur_scope: Tuple[str, ...] = ()
    gi = cur_dir / ".gitignore"
    watched.append(str(gi))
    ignore_files.append((gi, cur_scope))
    for seg in rel_parts:
        cur_dir = cur_dir / seg
        cur_scope = cur_scope + (seg,)
        gi = cur_dir / ".gitignore"
        watched.append(str(gi))
        ignore_files.append((gi, cur_scope))

    for extra_parts in ((".agents",), (".agents", "skills")):
        sub_dir = ws_real.joinpath(*extra_parts)
        gi = sub_dir / ".gitignore"
        watched.append(str(gi))
        ignore_files.append((gi, rel_parts + extra_parts))

    verdict = _eval_gitignore_for_agents_probe(ignore_files, probe_parts, eff_ignorecase)
    if verdict is None:
        return None, watched
    return {
        "isGitRepo": True,
        "agentsIgnored": bool(verdict),
        "gitExcludePath": display_path(exclude_path, home_dir),
    }, watched


def _run_git_safe_fallback_collect_watched(ws_path: pathlib.Path, ep: Optional[pathlib.Path], tgi: Optional[pathlib.Path], global_watched: Sequence[str]) -> List[str]:
    watched = [
        *global_watched,
        str(ws_path / ".git"),
        str(ws_path / ".gitignore"),
        str(ws_path / ".agents" / ".gitignore"),
        str(ws_path / ".agents" / "skills" / ".gitignore"),
    ]
    if (loc_ex := _resolve_local_git_exclude_path(ws_path)) is not None:
        watched.append(str(loc_ex))
    if ep is not None:
        watched.append(str(ep))
    if tgi is not None:
        watched.append(str(tgi))
    return list(dict.fromkeys(watched))


def get_manage_usage_telemetry(
    store: Any,
    workspaces: Sequence[WorkspaceNode],
    base_inv: Dict[str, Any],
    *,
    default_repo_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Compute the compact usage-telemetry delta for `GET /api/manage/usage-telemetry`.

    Merging this payload onto `?usage=0` inventory produces 100% identical settled state
    as full `GET /api/manage/inventory` (`usage=1`).
    """
    _ = default_repo_path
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
    usage_tel = store.get_config_usage_telemetry(
        workspaces,
        known_skill_slugs=known_slugs,
        mcp_server_aliases=mcp_aliases,
    )
    return build_manage_usage_telemetry_delta(base_inv, usage_tel)


def build_manage_usage_telemetry_delta(
    base_inv: Dict[str, Any],
    usage_telemetry: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Format raw `store.get_config_usage_telemetry` output into the exact Manage delta contract."""
    ut = usage_telemetry if isinstance(usage_telemetry, dict) else {}
    ws_tel_raw = ut.get("workspaces") if isinstance(ut.get("workspaces"), dict) else {}
    sk_tel_raw = ut.get("skills") if isinstance(ut.get("skills"), dict) else {}
    mcp_tel_raw = ut.get("mcp") if isinstance(ut.get("mcp"), dict) else {}

    ws_delta: Dict[str, Dict[str, Any]] = {}
    for w in base_inv.get("workspaces") or ():
        wid = str(w.get("id") or "")
        if not wid:
            continue
        wt = ws_tel_raw.get(wid)
        wt_d = wt if isinstance(wt, dict) else {}
        ws_delta[wid] = {
            "sessionCount": int(wt_d.get("sessionCount") or 0),
            "runningSessionCount": int(wt_d.get("runningSessionCount") or 0),
            "lastActiveIso": str(wt_d.get("lastActiveIso") or ""),
        }

    skills_by_id: Dict[str, Dict[str, Any]] = {}
    for sk in base_inv.get("skills") or ():
        sid = str(sk.get("id") or "")
        slug = str(sk.get("slug") or "")
        u_s = sk_tel_raw.get(slug.lower()) or sk_tel_raw.get(slugify_id(slug))
        if sid and isinstance(u_s, dict):
            skills_by_id[sid] = u_s

    mcp_by_id: Dict[str, Dict[str, Any]] = {}
    for m in base_inv.get("mcpServers") or ():
        mid = str(m.get("id") or "")
        srv_name = str(m.get("name") or m.get("title") or "").replace("MCP · ", "").strip().lower()
        p_owner = str(m.get("pluginName") or "").strip().lower()
        u_m = (
            mcp_tel_raw.get(srv_name)
            or mcp_tel_raw.get(slugify_id(srv_name))
            or mcp_tel_raw.get(srv_name.replace("-", "_"))
            or (mcp_tel_raw.get(p_owner) if p_owner else None)
            or (mcp_tel_raw.get(slugify_id(p_owner)) if p_owner else None)
        )
        if mid and isinstance(u_m, dict):
            mcp_by_id[mid] = u_m

    total_s = int(ut.get("totalSessions") or 0)
    running_s = int(ut.get("runningSessions") or 0)
    return {
        "totalSessions": total_s,
        "runningSessions": running_s,
        "usageTelemetry": {"totalSessions": total_s, "runningSessions": running_s},
        "workspaces": ws_delta,
        "skills": sk_tel_raw,
        "skillsById": skills_by_id,
        "mcp": mcp_tel_raw,
        "mcpById": mcp_by_id,
    }


def merge_manage_usage_telemetry(inv_no_usage: Dict[str, Any], delta: Dict[str, Any]) -> Dict[str, Any]:
    """Merge a `get_manage_usage_telemetry` delta onto a `?usage=0` inventory payload."""
    empty_u = {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}}
    out = copy.deepcopy(inv_no_usage)
    ws_map = delta.get("workspaces") if isinstance(delta.get("workspaces"), dict) else {}
    for w in out.get("workspaces") or ():
        wt = ws_map.get(str(w.get("id") or ""))
        wt_d = wt if isinstance(wt, dict) else {}
        w["sessionCount"] = int(wt_d.get("sessionCount") or 0)
        w["runningSessionCount"] = int(wt_d.get("runningSessionCount") or 0)
        w["lastActiveIso"] = str(wt_d.get("lastActiveIso") or "")

    sk_by_id = delta.get("skillsById") if isinstance(delta.get("skillsById"), dict) else {}
    sk_raw = delta.get("skills") if isinstance(delta.get("skills"), dict) else {}
    out["skills"] = [
        {
            **sk,
            "usage": copy.deepcopy(
                sk_by_id.get(str(sk.get("id") or ""))
                or sk_raw.get(str(sk.get("slug") or "").lower())
                or sk_raw.get(slugify_id(str(sk.get("slug") or "")))
                or empty_u
            ),
        }
        for sk in (out.get("skills") or ())
    ]

    mcp_by_id = delta.get("mcpById") if isinstance(delta.get("mcpById"), dict) else {}
    mcp_raw = delta.get("mcp") if isinstance(delta.get("mcp"), dict) else {}
    mcp_out = []
    for m in out.get("mcpServers") or ():
        mid = str(m.get("id") or "")
        srv_name = str(m.get("name") or m.get("title") or "").replace("MCP · ", "").strip().lower()
        p_owner = str(m.get("pluginName") or "").strip().lower()
        u_m = (
            mcp_by_id.get(mid)
            or mcp_raw.get(srv_name)
            or mcp_raw.get(slugify_id(srv_name))
            or mcp_raw.get(srv_name.replace("-", "_"))
            or (mcp_raw.get(p_owner) if p_owner else None)
            or (mcp_raw.get(slugify_id(p_owner)) if p_owner else None)
            or empty_u
        )
        mcp_out.append({**m, "usage": copy.deepcopy(u_m)})
    out["mcpServers"] = mcp_out

    ut = delta.get("usageTelemetry") if isinstance(delta.get("usageTelemetry"), dict) else delta
    out["usageTelemetry"] = {
        "totalSessions": int(ut.get("totalSessions") or 0),
        "runningSessions": int(ut.get("runningSessions") or 0),
    }
    return out


class SkillManager:
    def __init__(
        self, home_dir: Optional[pathlib.Path] = None, code_root: Optional[pathlib.Path] = None,
        global_agents_dir: Optional[pathlib.Path] = None, gemini_dir: Optional[pathlib.Path] = None,
        store_dir: Optional[pathlib.Path] = None, backup_root: Optional[pathlib.Path] = None,
        http_fetcher: Optional[HttpFetcher] = None,
    ) -> None:
        self.home_dir = (home_dir or pathlib.Path.home()).expanduser()
        self._explicit_code_root = code_root.expanduser() if code_root is not None else None
        self._explicit_store_dir = store_dir.expanduser() if store_dir is not None else None
        self._explicit_backup_root = backup_root.expanduser() if backup_root is not None else None
        cfg = self._get_settings()
        self.code_root, self.store_dir, self.backup_root = cfg.code_root, cfg.store_dir, cfg.backup_root
        self.global_agents_dir = (global_agents_dir or (self.home_dir / ".agents")).expanduser()
        self.gemini_dir = (gemini_dir or (self.home_dir / ".gemini")).expanduser()
        self.http_fetcher: HttpFetcher = http_fetcher or (lambda u, h: _default_http_fetcher(u, h, timeout=self._get_settings().github_timeout_sec))

    def _get_settings(self) -> LensSettings:
        ov = {k: v for k, v in (("code_root", self._explicit_code_root), ("store_dir", self._explicit_store_dir), ("backup_root", self._explicit_backup_root)) if v is not None}
        return load_settings(home_dir=self.home_dir, cli_overrides=ov or None)

    def _new_backup_dir(self, tag: str) -> pathlib.Path:
        invalidate_manage_inventory_cache()
        bdir = self.backup_root / f"{dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')[:20]}-{safe_slug(tag, 'op')}"
        bdir.mkdir(parents=True, exist_ok=True)
        return bdir

    def _github_headers(self, url: Optional[str] = None) -> Dict[str, str]:
        cfg = self._get_settings()
        headers = {"User-Agent": "agent-lens/2.0", "Accept": "application/vnd.github+json"}
        if cfg.github_token:
            api_host = (urlparse(cfg.github_api_base).hostname or "").lower()
            if api_host and ((urlparse(url).hostname or "").lower() if url else api_host) == api_host:
                headers["Authorization"] = f"Bearer {cfg.github_token}"
        return headers

    def fetch_github_latest_commit(self, owner: str, repo: str, ref: str = "", subpath: str = "") -> Dict[str, str]:
        if not owner or not repo:
            return {}
        params = {"per_page": "1", **({"sha": ref} if ref else {}), **({"path": subpath.strip("/")} if subpath else {})}
        url = f"{self._get_settings().github_api_base}/repos/{quote(owner)}/{quote(repo)}/commits?{urlencode(params)}"
        try:
            st, body, _ = self.http_fetcher(url, self._github_headers(url))
            if st != 200 or not isinstance(data := json.loads(body.decode("utf-8", errors="replace")), list) or not data or not isinstance(data[0], dict):
                return {}
            c = data[0].get("commit") if isinstance(data[0].get("commit"), dict) else {}
            comm = c.get("committer") if isinstance(c.get("committer"), dict) else {}
            auth = c.get("author") if isinstance(c.get("author"), dict) else {}
            msg = str(c.get("message") or "").strip()
            return {"remoteCommitSha": str(data[0].get("sha") or "").strip(), "remoteCommitDate": str(comm.get("date") or auth.get("date") or "").strip(), "remoteCommitMessage": msg.splitlines()[0][:140] if msg else ""}
        except (RuntimeError, OSError, json.JSONDecodeError, ValueError):
            return {}

    def _upload_root(self) -> pathlib.Path:
        return self.backup_root.parent / "agent-lens-uploads"

    def _prune_expired_uploads(self) -> None:
        if not (root := self._upload_root()).is_dir():
            return
        now = time.time()
        try:
            for ch in root.iterdir():
                try:
                    if now - ch.stat().st_mtime > UPLOAD_TTL_SECONDS:
                        shutil.rmtree(ch, ignore_errors=True)
                except OSError:
                    continue
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    def _stage_upload(self, upload: Dict[str, Any]) -> Tuple[str, pathlib.Path, str]:
        self._prune_expired_uploads()
        fn = pathlib.PurePosixPath(str(upload.get("filename") or "").replace("\\", "/")).name.strip()
        if not fn or fn in (".", ".."):
            raise ValueError("Invalid upload filename.")
        is_zip, is_md = fn.lower().endswith(".zip"), _is_markdown_filename(fn)
        if not is_zip and not is_md:
            raise ValueError("Only .zip, .md, or .markdown uploads are supported.")
        raw_b64 = upload.get("contentBase64")
        if not isinstance(raw_b64, str) or not (b64 := raw_b64.strip()):
            raise ValueError("Uploaded file content is empty.")
        if b64.startswith("data:") and "," in b64:
            b64 = b64.split(",", 1)[1].strip()
        try:
            raw_bytes = base64.b64decode(b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Invalid upload file encoding. Please choose the file again.") from exc
        if not raw_bytes:
            raise ValueError("Uploaded file content is empty.")
        if is_zip and len(raw_bytes) > MAX_ARCHIVE_BYTES:
            raise ValueError("File exceeds the 10 MB limit. Please trim and retry.")
        if is_md and len(raw_bytes) > MAX_DOWNLOAD_FILE_BYTES:
            raise ValueError("Markdown file exceeds the 5 MB safety limit.")
        token = secrets.token_hex(16)
        tdir = self._upload_root() / token
        tdir.mkdir(parents=True, exist_ok=True)
        stored_name = f"{safe_slug(pathlib.PurePosixPath(fn).stem, fallback='upload')}{'.zip' if is_zip else ('.markdown' if fn.lower().endswith('.markdown') else '.md')}"
        stored_path = tdir / stored_name
        stored_path.write_bytes(raw_bytes)
        (tdir / "meta.json").write_text(json.dumps({"filename": fn, "storedName": stored_name, "createdAt": time.time()}, ensure_ascii=False) + "\n", encoding="utf-8")
        return token, stored_path, fn

    def _resolve_upload_token(self, upload_token: str) -> Tuple[pathlib.Path, str]:
        self._prune_expired_uploads()
        token = (upload_token or "").strip()
        if not _UPLOAD_TOKEN_RE.match(token):
            raise ValueError("Invalid upload token. Please choose or drop the file again.")
        root = self._upload_root()
        tdir = root / token
        if not _is_within(os.path.realpath(str(tdir)), os.path.realpath(str(root))) or os.path.realpath(str(tdir)) == os.path.realpath(str(root)) or not tdir.is_dir():
            raise FileNotFoundError("Uploaded file expired or not found. Please choose or drop the file again.")
        if not (meta := safe_load_json(tdir / "meta.json")):
            raise FileNotFoundError("Uploaded file metadata missing. Please choose or drop the file again.")
        stored_name = str(meta.get("storedName") or "").strip()
        if not stored_name or "/" in stored_name or "\\" in stored_name or stored_name in (".", ".."):
            raise ValueError("Invalid upload filename.")
        if not (sp := tdir / stored_name).is_file():
            raise FileNotFoundError("Uploaded file expired or not found. Please choose or drop the file again.")
        return sp, str(meta.get("filename") or stored_name).strip()

    def _fetch_github_tree(self, owner: str, repo: str, ref: str, subpath: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        cfg = self._get_settings()
        files, skill_text, exact_md, base_prefix = [], None, False, subpath.strip("/")

        def _walk(cur: str, depth: int) -> None:
            nonlocal skill_text, exact_md
            if depth > MAX_GITHUB_DEPTH or len(files) >= MAX_GITHUB_FILES:
                return
            enc = "/".join(quote(seg, safe="") for seg in cur.split("/") if seg)
            url = f"{cfg.github_api_base}/repos/{quote(owner)}/{quote(repo)}/contents" + (f"/{enc}" if enc else "") + (f"?ref={quote(ref, safe='')}" if ref else "")
            st, body, _ = self.http_fetcher(url, self._github_headers(url))
            if st == 404:
                raise FileNotFoundError(f"Path not found on GitHub: {owner}/{repo}/{cur}")
            if st in (401, 403):
                raise PermissionError("GitHub API rate-limited or unauthorized.")
            if st != 200:
                raise RuntimeError(f"GitHub API returned unexpected status: {st}")
            payload = json.loads(body.decode("utf-8", errors="replace"))
            for item in (payload if isinstance(payload, list) else [payload]):
                if len(files) >= MAX_GITHUB_FILES or not isinstance(item, dict):
                    break
                ipath = str(item.get("path") or "").strip("/")
                if item.get("type") == "dir":
                    _walk(ipath, depth + 1)
                elif item.get("type") == "file":
                    rel = ipath[len(base_prefix) + 1 :] if (base_prefix and ipath.startswith(base_prefix + "/")) else (pathlib.PurePosixPath(ipath).name if base_prefix and ipath == base_prefix else ipath)
                    files.append({"path": rel, "size": int(item.get("size") or 0), "downloadUrl": str(item.get("download_url") or "")})
                    if "/" not in rel and _is_skill_entry_filename(rel) and (skill_text is None or (rel.lower() == "skill.md" and not exact_md)):
                        txt = None
                        if item.get("encoding") == "base64" and isinstance(item.get("content"), str):
                            try:
                                txt = base64.b64decode(item["content"]).decode("utf-8", errors="replace")
                            except Exception:
                                txt = None
                        if txt is None and item.get("download_url"):
                            st2, b2, _ = self.http_fetcher(str(item["download_url"]), {"User-Agent": "agent-lens/2.0"})
                            if st2 == 200:
                                txt = b2.decode("utf-8", errors="replace")
                        if txt is not None:
                            skill_text, exact_md = txt, (rel.lower() == "skill.md")

        try:
            _walk(base_prefix, 0)
        except PermissionError:
            eff_ref = ref or "main"
            for entry_name in ("SKILL.md", "SKILL.markdown"):
                rp = f"{base_prefix}/{entry_name}" if base_prefix else entry_name
                rurl = f"https://raw.githubusercontent.com/{quote(owner)}/{quote(repo)}/{quote(eff_ref, safe='')}/{rp}"
                st_r, b_r, _ = self.http_fetcher(rurl, {"User-Agent": "agent-lens/2.0"})
                if st_r == 200:
                    skill_text = b_r.decode("utf-8", errors="replace")
                    files = [{"path": "SKILL.md", "size": len(b_r), "downloadUrl": rurl}]
                    break
            else:
                raise
        return _normalize_skill_entry_in_files(files)[0], skill_text

    def _list_local_skill_dir(self, local_dir: pathlib.Path) -> Tuple[List[Dict[str, Any]], str]:
        if not local_dir.is_dir():
            raise FileNotFoundError(f"Local directory not found: {local_dir}")
        if (entry := _find_skill_entry_in_dir(local_dir)) is None:
            raise FileNotFoundError(f"Missing SKILL.md in directory: {local_dir}")
        files, root_real = [], os.path.realpath(str(local_dir))
        for dp, dns, fns in os.walk(root_real):
            rel_dir = os.path.relpath(dp, root_real)
            depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
            dns[:] = sorted(d for d in dns if not d.startswith(".") and d not in _SUBDIR_SKIP_NAMES and depth < MAX_GITHUB_DEPTH)
            for fn in sorted(fns):
                if fn.startswith(".") or len(files) >= MAX_GITHUB_FILES:
                    continue
                ff = os.path.join(dp, fn)
                try:
                    sz = os.path.getsize(ff)
                except OSError:
                    sz = 0
                files.append({"path": fn if rel_dir == "." else pathlib.PurePosixPath(rel_dir.replace(os.sep, "/"), fn).as_posix(), "size": sz, "localFile": ff})
        return _normalize_skill_entry_in_files(files)[0], entry.read_text(encoding="utf-8", errors="replace")

    def _fetch_github_default_branch(self, owner: str, repo: str) -> str:
        url = f"{self._get_settings().github_api_base}/repos/{quote(owner)}/{quote(repo)}"
        try:
            st, body, _ = self.http_fetcher(url, self._github_headers(url))
            if st == 200 and isinstance(d := json.loads(body.decode("utf-8", errors="replace")), dict):
                return str(d.get("default_branch") or "").strip()
        except (RuntimeError, OSError, json.JSONDecodeError, ValueError) as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        return ""

    def _fetch_github_raw_file(self, owner: str, repo: str, ref_hint: str, full_repo_path: str) -> Tuple[bytes, str]:
        enc = "/".join(quote(seg, safe="") for seg in full_repo_path.strip("/").split("/") if seg)
        last_st = 404
        for cref in ([ref_hint] if ref_hint else ["HEAD", "main", "master"]):
            url = f"https://raw.githubusercontent.com/{quote(owner)}/{quote(repo)}/{quote(cref, safe='')}/{enc}"
            last_st, body, _ = self.http_fetcher(url, {"User-Agent": "agent-lens/2.0"})
            if last_st == 200:
                return body, url
            if last_st in (401, 403):
                raise PermissionError(_AUTH_URL_ERROR_MSG)
        raise RuntimeError(f"Failed to download GitHub skill file (HTTP {last_st}): {full_repo_path}")

    def _finalize_discovery(
        self, *, source_kind: str, normalized_source: str, has_root: bool, nested_subpaths: Sequence[str],
        build_item: Callable[[str], Dict[str, Any]], filter_subpaths: Optional[Sequence[str]],
        empty_err: str, missing_sub_err: str, use_item_norm: bool = False,
    ) -> Dict[str, Any]:
        if has_root:
            it = build_item("")
            return {"mode": "single", "sourceKind": source_kind, "normalizedSource": it["normalizedSource"] if use_item_norm else normalized_source, "hint": it["hint"], "selectedSubpath": "", "items": [it]}
        if not nested_subpaths:
            raise FileNotFoundError(empty_err)
        if len(nested_subpaths) == 1:
            sub = nested_subpaths[0]
            it = build_item(sub)
            auto_hint = f"Auto-located subdirectory {sub}" + (f"（{it['hint']}）" if it["hint"] else "")
            it["hint"] = auto_hint
            return {"mode": "single", "sourceKind": source_kind, "normalizedSource": it["normalizedSource"] if use_item_norm else normalized_source, "hint": auto_hint, "selectedSubpath": sub, "items": [it]}
        if filter_subpaths is not None:
            valid = set(nested_subpaths)
            items = []
            for raw_sub in filter_subpaths:
                cs = _safe_rel_path(raw_sub).as_posix() if raw_sub else ""
                if cs not in valid:
                    raise FileNotFoundError(f"{missing_sub_err}: {raw_sub}")
                items.append(build_item(cs))
        else:
            items = [build_item(sub) for sub in nested_subpaths[:MAX_COLLECTION_CANDIDATES]]
        return {"mode": "collection", "sourceKind": source_kind, "normalizedSource": normalized_source, "hint": "", "selectedSubpath": "", "items": items}

    def _build_standalone_markdown_item(self, raw_bytes: bytes, filename: str, parent_segment: str, source_kind: str, normalized_source: str) -> Dict[str, Any]:
        if len(raw_bytes) > MAX_DOWNLOAD_FILE_BYTES:
            raise ValueError("Markdown file exceeds the 5 MB safety limit.")
        if b"\x00" in raw_bytes[:2048]:
            raise ValueError("File is not a valid text Markdown file.")
        text = raw_bytes.decode("utf-8", errors="replace")
        fm_name, display_name, desc = _parse_skill_metadata(text, pathlib.PurePosixPath(filename).stem if filename else "skill")
        slug = _derive_standalone_slug(fm_name, filename=filename, parent_segment=parent_segment)
        return {
            "subpath": "", "slug": slug, "name": display_name, "description": desc, "skillText": text,
            "files": [{"path": "SKILL.md", "size": len(raw_bytes), "bytes": raw_bytes}],
            "sourceKind": source_kind, "normalizedSource": normalized_source, "installSource": normalized_source,
            "hint": f"Normalized single file '{filename}' to {slug}/SKILL.md" if filename and filename != "SKILL.md" else "",
            "sidecarExtra": {"owner": "", "repo": "", "ref": "", "subpath": ""},
        }

    def _discover_from_zip_bytes(self, zip_bytes: bytes, archive_name: str, source_kind: str, normalized_source: str, filter_subpaths: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        extracted, wrapper = _read_zip_safely(zip_bytes)
        all_paths = sorted(extracted)
        has_root, nested = _discover_skill_subpaths_from_paths(all_paths, max_depth=MAX_SKILL_SCAN_DEPTH)

        def _build(sub: str) -> Dict[str, Any]:
            pre = f"{sub}/" if sub else ""
            matched = [(rp, inner) for rp in all_paths if (not pre or rp.startswith(pre)) and (inner := rp[len(pre):]) and len(inner.split("/")) - 1 <= MAX_GITHUB_DEPTH]
            matched.sort(key=lambda pair: (0 if ("/" not in pair[1] and _is_skill_entry_filename(pair[1])) else 1, pair[1]))
            raw_files, entry_bytes, exact_md = [], None, False
            for rp, inner in matched[:MAX_GITHUB_FILES]:
                data = extracted[rp]
                raw_files.append({"path": inner, "size": len(data), "bytes": data})
                if "/" not in inner and _is_skill_entry_filename(inner) and (entry_bytes is None or (inner.lower() == "skill.md" and not exact_md)):
                    entry_bytes, exact_md = data, inner.lower() == "skill.md"
            if entry_bytes is None:
                raise FileNotFoundError(f"Missing SKILL.md in archive subdirectory: {sub or '/'}")
            norm_files, was_md = _normalize_skill_entry_in_files(raw_files)
            txt = entry_bytes.decode("utf-8", errors="replace")
            astem = pathlib.PurePosixPath(archive_name).stem if archive_name else "skill"
            fm_name, dname, desc = _parse_skill_metadata(txt, sub.split("/")[-1] if sub else (wrapper or astem))
            slug = safe_slug(sub.split("/")[-1], fallback=safe_slug(fm_name)) if sub else (safe_slug(fm_name, fallback="") or safe_slug(wrapper, fallback="") or safe_slug(astem))
            return {
                "subpath": sub, "slug": slug, "name": dname, "description": desc, "skillText": txt, "files": norm_files,
                "sourceKind": source_kind, "normalizedSource": normalized_source, "installSource": normalized_source,
                "hint": "Detected SKILL.markdown; will normalize to SKILL.md on install" if was_md else "",
                "sidecarExtra": {"owner": "", "repo": "", "ref": "", "subpath": sub},
            }

        return self._finalize_discovery(
            source_kind=source_kind, normalized_source=normalized_source, has_root=has_root, nested_subpaths=nested,
            build_item=_build, filter_subpaths=filter_subpaths,
            empty_err="No SKILL.md or SKILL.markdown found in archive (scanned up to 3 levels)",
            missing_sub_err="Specified skill subdirectory not found in archive",
        )

    def _discover_from_local_dir(self, local_dir: pathlib.Path, filter_subpaths: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        if not local_dir.is_dir():
            raise FileNotFoundError(f"Local directory not found: {local_dir}")
        root_real = os.path.realpath(str(local_dir))
        has_root = _find_skill_entry_in_dir(local_dir) is not None
        nested: List[str] = []
        if not has_root:
            def _scan(cur: pathlib.Path, rel_parts: List[str], depth: int) -> None:
                if depth > MAX_SKILL_SCAN_DEPTH:
                    return
                try:
                    children = sorted(cur.iterdir(), key=lambda p: p.name)
                except OSError:
                    return
                for ch in children:
                    if ch.name.startswith(".") or ch.name in _SUBDIR_SKIP_NAMES:
                        continue
                    try:
                        if ch.is_symlink() or not ch.is_dir():
                            continue
                    except OSError:
                        continue
                    nxt = rel_parts + [ch.name]
                    if _find_skill_entry_in_dir(ch) is not None:
                        nested.append("/".join(nxt))
                    elif depth < MAX_SKILL_SCAN_DEPTH:
                        _scan(ch, nxt, depth + 1)
            _scan(local_dir, [], 1)
            nested.sort()

        def _build(sub: str) -> Dict[str, Any]:
            tdir = local_dir.joinpath(*sub.split("/")) if sub else local_dir
            if sub and not _is_within(os.path.realpath(str(tdir)), root_real):
                raise ValueError(f"Subdirectory escapes root boundary: {sub}")
            entry = _find_skill_entry_in_dir(tdir)
            files, txt = self._list_local_skill_dir(tdir)
            fm_name, dname, desc = _parse_skill_metadata(txt, tdir.name)
            return {
                "subpath": sub, "slug": safe_slug(tdir.name, fallback=safe_slug(fm_name)), "name": dname, "description": desc,
                "skillText": txt, "files": files, "sourceKind": "local", "normalizedSource": str(tdir), "installSource": str(tdir),
                "hint": "Detected SKILL.markdown; will normalize to SKILL.md on install" if entry and entry.name.lower() == "skill.markdown" else "",
                "sidecarExtra": {"owner": "", "repo": "", "ref": "", "subpath": ""},
            }

        return self._finalize_discovery(
            source_kind="local", normalized_source=str(local_dir), has_root=has_root, nested_subpaths=nested,
            build_item=_build, filter_subpaths=filter_subpaths,
            empty_err=f"No SKILL.md or SKILL.markdown found in directory (scanned up to 3 levels): {local_dir}",
            missing_sub_err="Specified skill subdirectory not found in local directory", use_item_norm=True,
        )

    def _discover_github_source(self, spec: Dict[str, Any], filter_subpaths: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        owner, repo, ref, base_prefix = spec["owner"], spec["repo"], spec.get("ref", ""), spec.get("subpath", "").strip("/")
        turl = f"{self._get_settings().github_api_base}/repos/{quote(owner)}/{quote(repo)}/git/trees/{quote(ref or 'HEAD', safe='')}?recursive=1"
        tree_blobs, truncated, use_trees = [], False, False
        try:
            st, body, _ = self.http_fetcher(turl, self._github_headers(turl))
            if st == 200 and isinstance(pt := json.loads(body.decode("utf-8", errors="replace")), dict) and isinstance(pt.get("tree"), list):
                truncated = bool(pt.get("truncated"))
                tree_blobs = [{"path": str(it["path"]).strip("/"), "size": int(it.get("size") or 0)} for it in pt["tree"] if isinstance(it, dict) and it.get("type") == "blob" and str(it.get("path") or "").strip("/")]
                use_trees = True
        except (RuntimeError, OSError, json.JSONDecodeError, ValueError):
            use_trees = False

        if use_trees:
            rel_map = {}
            for b in tree_blobs:
                ip = b["path"]
                if base_prefix and not ip.startswith(base_prefix + "/"):
                    continue
                rel = ip[len(base_prefix) + 1 :] if base_prefix else ip
                parts = [p for p in rel.split("/") if p]
                if parts and not any(p.startswith(".") or p in _SUBDIR_SKIP_NAMES for p in parts):
                    rel_map[rel] = {"path": rel, "fullPath": ip, "size": b["size"]}
            all_rel = sorted(rel_map)
            has_root, nested = _discover_skill_subpaths_from_paths(all_rel, max_depth=MAX_SKILL_SCAN_DEPTH)
            if has_root or nested or not truncated:
                url_ref = ref or ((self._fetch_github_default_branch(owner, repo) or "main") if (base_prefix or nested) else "")
                raw_ref_hint = ref or (url_ref if url_ref and url_ref != "main" else "")

                def _build_gh(rel_sub: str) -> Dict[str, Any]:
                    pre = f"{rel_sub}/" if rel_sub else ""
                    full_sub = f"{base_prefix}/{rel_sub}" if (base_prefix and rel_sub) else (rel_sub or base_prefix)
                    matched = [(rp, inner) for rp in all_rel if (not pre or rp.startswith(pre)) and (inner := rp[len(pre):]) and len(inner.split("/")) - 1 <= MAX_GITHUB_DEPTH]
                    matched.sort(key=lambda pair: (0 if ("/" not in pair[1] and _is_skill_entry_filename(pair[1])) else 1, pair[1]))
                    raw_files, entry_fp, exact_md = [], "", False
                    for rp, inner in matched[:MAX_GITHUB_FILES]:
                        bi = rel_map[rp]
                        raw_files.append({"path": inner, "size": bi["size"], "fullPath": bi["fullPath"], "downloadUrl": ""})
                        if "/" not in inner and _is_skill_entry_filename(inner) and (not entry_fp or (inner.lower() == "skill.md" and not exact_md)):
                            entry_fp, exact_md = bi["fullPath"], inner.lower() == "skill.md"
                    if not entry_fp:
                        raise FileNotFoundError(f"Missing SKILL.md in GitHub subdirectory: {owner}/{repo}/{full_sub}")
                    ebytes, used_url = self._fetch_github_raw_file(owner, repo, raw_ref_hint, entry_fp)
                    m_ref = re.match(r"^https://raw\.githubusercontent\.com/[^/]+/[^/]+/([^/]+)/", used_url)
                    eff_raw_ref = unquote(m_ref.group(1)) if m_ref else (raw_ref_hint or "HEAD")
                    for rf in raw_files:
                        enc_fp = "/".join(quote(seg, safe="") for seg in rf["fullPath"].split("/") if seg)
                        rf["downloadUrl"] = f"https://raw.githubusercontent.com/{quote(owner)}/{quote(repo)}/{quote(eff_raw_ref, safe='')}/{enc_fp}"
                    norm_files, was_md = _normalize_skill_entry_in_files(raw_files)
                    txt = ebytes.decode("utf-8", errors="replace")
                    fname = full_sub.split("/")[-1] if full_sub else repo
                    fm_name, dname, desc = _parse_skill_metadata(txt, fname)
                    eff_br = ref or url_ref or (eff_raw_ref if eff_raw_ref != "HEAD" else "main")
                    norm_url = f"https://github.com/{owner}/{repo}/tree/{eff_br}/{full_sub}" if full_sub else (f"https://github.com/{owner}/{repo}/tree/{ref}" if ref else f"https://github.com/{owner}/{repo}")
                    return {
                        "subpath": rel_sub, "slug": safe_slug(fname, fallback=safe_slug(fm_name)), "name": dname, "description": desc,
                        "skillText": txt, "files": norm_files, "sourceKind": "github", "normalizedSource": norm_url, "installSource": norm_url,
                        "hint": "Detected SKILL.markdown; will normalize to SKILL.md on install" if was_md else "",
                        "sidecarExtra": {"owner": owner, "repo": repo, "ref": ref or (url_ref if full_sub else ""), "subpath": full_sub},
                    }

                return self._finalize_discovery(
                    source_kind="github", normalized_source=spec["normalizedSource"], has_root=has_root, nested_subpaths=nested,
                    build_item=_build_gh, filter_subpaths=filter_subpaths,
                    empty_err=f"No SKILL.md or SKILL.markdown found at GitHub path (scanned up to 3 levels): {owner}/{repo}",
                    missing_sub_err="Specified skill subdirectory not found in GitHub repo", use_item_norm=True,
                )

        files, skill_text = self._fetch_github_tree(owner, repo, ref, base_prefix)
        if skill_text is None:
            raise FileNotFoundError("No SKILL.md found in this GitHub directory; verify the path points to a skill folder.")
        fm_name, dname, desc = _parse_skill_metadata(skill_text, spec["suggestedSlug"])
        hint = "Detected SKILL.markdown; will normalize to SKILL.md on install" if any(str(f.get("origPath") or "").lower() == "skill.markdown" for f in files) else ""
        item = {
            "subpath": "", "slug": safe_slug(spec["suggestedSlug"] or fm_name or dname), "name": dname, "description": desc,
            "skillText": skill_text, "files": files, "sourceKind": "github", "normalizedSource": spec["normalizedSource"],
            "installSource": spec["normalizedSource"], "hint": hint, "sidecarExtra": {"owner": owner, "repo": repo, "ref": ref, "subpath": base_prefix},
        }
        return {"mode": "single", "sourceKind": "github", "normalizedSource": spec["normalizedSource"], "hint": hint, "selectedSubpath": "", "items": [item]}

    def _discover_from_uploaded_file(self, stored_path: pathlib.Path, orig_filename: str, token: str, filter_subpaths: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        raw_bytes = stored_path.read_bytes()
        if orig_filename.lower().endswith(".zip"):
            res = self._discover_from_zip_bytes(raw_bytes, orig_filename, "upload", orig_filename, filter_subpaths=filter_subpaths)
        else:
            it = self._build_standalone_markdown_item(raw_bytes, orig_filename, "", "upload", orig_filename)
            res = {"mode": "single", "sourceKind": "upload", "normalizedSource": orig_filename, "hint": it["hint"], "selectedSubpath": "", "items": [it]}
        return {**res, "uploadToken": token, "uploadFilename": orig_filename}

    def _discover_source(self, raw_source: str, upload: Optional[Dict[str, Any]] = None, upload_token: Optional[str] = None, filter_subpaths: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        if upload is not None:
            tok, sp, fn = self._stage_upload(upload)
            return self._discover_from_uploaded_file(sp, fn, tok, filter_subpaths=filter_subpaths)
        if upload_token:
            sp, fn = self._resolve_upload_token(upload_token)
            return self._discover_from_uploaded_file(sp, fn, upload_token.strip(), filter_subpaths=filter_subpaths)
        spec = parse_skill_source(raw_source, home_dir=self.home_dir)
        if spec["kind"] == "github":
            return self._discover_github_source(spec, filter_subpaths=filter_subpaths)
        if spec["kind"] == "url":
            st, body, _ = self.http_fetcher(spec["url"], {"User-Agent": "agent-lens/2.0"})
            if st in (401, 403):
                raise PermissionError(_AUTH_URL_ERROR_MSG)
            if st == 404:
                raise FileNotFoundError(f"Remote file not found (HTTP 404): {spec['url']}")
            if st != 200:
                raise RuntimeError(f"Failed to download URL (HTTP {st}): {spec['url']}")
            if spec.get("urlType") == "zip":
                return self._discover_from_zip_bytes(body, spec.get("filename") or "archive.zip", "url", spec["normalizedSource"], filter_subpaths=filter_subpaths)
            it = self._build_standalone_markdown_item(body, spec.get("filename") or "SKILL.md", spec.get("parentSegment") or "", "url", spec["normalizedSource"])
            return {"mode": "single", "sourceKind": "url", "normalizedSource": spec["normalizedSource"], "hint": it["hint"], "selectedSubpath": "", "items": [it]}
        lp: pathlib.Path = spec["localPath"]
        lk = spec.get("localKind") or "dir"
        if lk == "zip":
            if lp.stat().st_size > MAX_ARCHIVE_BYTES:
                raise ValueError("Archive exceeds the 10 MB safety limit. Please trim and retry.")
            return self._discover_from_zip_bytes(lp.read_bytes(), lp.name, "local", str(lp), filter_subpaths=filter_subpaths)
        if lk == "markdown":
            if lp.stat().st_size > MAX_DOWNLOAD_FILE_BYTES:
                raise ValueError("Markdown file exceeds the 5 MB safety limit.")
            it = self._build_standalone_markdown_item(lp.read_bytes(), lp.name, spec.get("parentSegment") or "", "local", str(lp))
            return {"mode": "single", "sourceKind": "local", "normalizedSource": str(lp), "hint": it["hint"], "selectedSubpath": "", "items": [it]}
        return self._discover_from_local_dir(lp, filter_subpaths=filter_subpaths)

    def _discover_local_skill_roots(self, workspaces: Sequence[WorkspaceNode]) -> List[pathlib.Path]:
        roots, seen, store_real = [], set(), os.path.realpath(str(self.store_dir))

        def _add(cand: pathlib.Path) -> None:
            try:
                if cand.is_dir() and (r := os.path.realpath(str(cand))) != store_real and not _is_within(r, store_real) and r not in seen:
                    seen.add(r)
                    roots.append(pathlib.Path(r))
            except OSError:
                return

        for item in self._get_settings().local_skill_roots:
            _add(expand_home_path(item, self.home_dir))
        sk_dirs = [self.global_agents_dir / "skills", self.home_dir / ".codex" / "skills", *(pathlib.Path(ws["fullPath"]) / ".agents" / "skills" for ws in workspaces)]
        for sk_dir in sk_dirs:
            try:
                if not sk_dir.is_dir():
                    continue
                for e in sk_dir.iterdir():
                    if not e.is_symlink():
                        continue
                    try:
                        tr = pathlib.Path(os.path.realpath(str(e)))
                    except OSError:
                        continue
                    if not tr.is_dir() or _is_within(str(tr), store_real):
                        continue
                    cur = tr
                    for _ in range(5):
                        if (cur / ".git").exists():
                            _add(cur)
                            break
                        if cur.parent == cur:
                            break
                        cur = cur.parent
            except OSError:
                continue
        return roots

    def _find_duplicates(self, slug: str, workspaces: Sequence[WorkspaceNode]) -> List[Dict[str, Any]]:
        dups, seen = [], set()
        reason = f"Matched by skill slug: {slug}"

        def _add(loc: str, p: pathlib.Path, label: str) -> None:
            if str(p) in seen:
                return
            seen.add(str(p))
            try:
                cl = line_count(p.resolve() / "SKILL.md") if (p.resolve() / "SKILL.md").is_file() else 0
            except OSError:
                cl = 0
            dups.append({"location": loc, "path": str(p), "label": label, "lines": cl, "matchReason": reason})

        if ((sc := self.store_dir / slug) / "SKILL.md").is_file():
            _add("store", sc, f"Installed in skill store: {display_path(sc, self.home_dir)}")
        if (gc := self.global_agents_dir / "skills" / slug).exists() or gc.is_symlink():
            _add("global", gc, f"Mounted in global directory: {display_path(gc, self.home_dir)}")
        gm = self.gemini_dir / "config" / "skills.json"
        for ms, md, _ in iter_skills_from_manifest(gm, gm.parent, self.home_dir, skip_symlinks=True):
            if safe_slug(ms) == slug:
                _add("global", md, f"Mounted via global manifest: {display_path(gm, self.home_dir)}")
        for ws in workspaces:
            wp = pathlib.Path(ws["fullPath"])
            if (wc := wp / ".agents" / "skills" / slug).exists() or wc.is_symlink():
                _add("workspace", wc, f"Mounted in workspace {ws['label']}")
            for ms, md, _ in iter_skills_from_manifest(wp / ".agents" / "skills.json", wp / ".agents", self.home_dir, skip_symlinks=True):
                if safe_slug(ms) == slug:
                    _add("workspace", md, f"Mounted in workspace {ws['label']} via skills.json")
        for sroot in self._discover_local_skill_roots(workspaces):
            try:
                for dp, dns, fns in os.walk(os.path.realpath(str(sroot))):
                    dns[:] = [d for d in dns if not d.startswith(".") and d not in _SUBDIR_SKIP_NAMES]
                    if "SKILL.md" in fns and safe_slug(os.path.basename(dp)) == slug:
                        _add("local-repo", pathlib.Path(dp), f"Copy exists in local source repo {sroot.name}: {display_path(pathlib.Path(dp), self.home_dir)}")
            except OSError:
                continue
        return dups

    def inspect_skill_source(self, raw_source: str, workspaces: Sequence[WorkspaceNode], upload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            disc = self._discover_source(raw_source, upload=upload)
            common = {
                "ok": True, "mode": disc["mode"], "sourceKind": disc["sourceKind"], "normalizedSource": disc["normalizedSource"],
                **({"uploadToken": disc["uploadToken"], "uploadFilename": disc["uploadFilename"]} if disc.get("uploadToken") else {}),
            }
            if disc["mode"] == "collection":
                cands = [{
                    "subpath": it["subpath"], "slug": it["slug"], "name": it["name"], "description": it["description"],
                    "lines": _line_count_text(it["skillText"]), "excerpt": _excerpt_from_text(it["skillText"], 60, 4500),
                    "fileCount": len(it["files"]), "files": [{"path": f["path"], "size": f["size"]} for f in it["files"]],
                    "installSource": it["installSource"], "duplicates": self._find_duplicates(it["slug"], workspaces),
                } for it in disc["items"]]
                return {**common, "defaultSelectAll": len(cands) <= 5, "candidates": cands, **({"hint": disc["hint"]} if disc.get("hint") else {})}
            it = disc["items"][0]
            hint = disc.get("hint") or it.get("hint") or ""
            return {
                **common, "slug": it["slug"], "name": it["name"], "description": it["description"],
                "lines": _line_count_text(it["skillText"]), "excerpt": _excerpt_from_text(it["skillText"], 60, 4500),
                "files": [{"path": f["path"], "size": f["size"]} for f in it["files"]],
                "duplicates": self._find_duplicates(it["slug"], workspaces),
                **({"selectedSubpath": disc["selectedSubpath"]} if disc.get("selectedSubpath") else {}),
                **({"hint": hint} if hint else {}),
            }
        except (ValueError, FileNotFoundError, PermissionError, RuntimeError, OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": str(exc)}

    def _update_skills_manifest(self, manifest_path: pathlib.Path, parent_dir_abs: str, slug: str, add: bool, backup_dir: Optional[pathlib.Path] = None) -> bool:
        parent_real = os.path.realpath(parent_dir_abs)
        is_global = os.path.realpath(str(manifest_path)) == os.path.realpath(str(self.gemini_dir / "config" / "skills.json"))
        existed = manifest_path.is_file()
        data = (safe_load_json(manifest_path) if existed else None) or {"entries": []}
        entries = list(data["entries"]) if isinstance(data.get("entries"), list) else []

        def _ep_real(ep_s: str) -> str:
            p = expand_home_path(ep_s, self.home_dir)
            return os.path.realpath(str(p if p.is_absolute() else (manifest_path.parent / p)))

        changed = False
        if add:
            m_idx = next((i for i, e in enumerate(entries) if isinstance(e, dict) and isinstance(e.get("path"), str) and isinstance(e.get("include_only"), list) and _ep_real(e["path"]) == parent_real), None)
            if m_idx is not None:
                ent = dict(entries[m_idx])
                inc = [str(x).strip() for x in ent["include_only"] if isinstance(x, str) and x.strip()]
                if slug not in inc:
                    inc.append(slug)
                    changed = True
                ent["path"], ent["include_only"] = str(pathlib.Path(parent_real)), sorted(set(inc))
                entries[m_idx] = ent
            else:
                entries.append({"path": str(pathlib.Path(parent_real)), "include_only": [slug]})
                changed = True
        else:
            new_entries = []
            for e in entries:
                if isinstance(e, dict) and isinstance(e.get("path"), str) and isinstance(e.get("include_only"), list) and _ep_real(e["path"]) == parent_real:
                    inc = [str(x).strip() for x in e["include_only"] if isinstance(x, str) and x.strip()]
                    if slug in inc:
                        changed = True
                        inc = [x for x in inc if x != slug]
                    if inc:
                        new_entries.append({**e, "include_only": sorted(set(inc))})
                    continue
                new_entries.append(e)
            entries = new_entries

        if not changed and (existed or not add):
            return False
        if existed and backup_dir is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(manifest_path), str(backup_dir / manifest_path.name))
        data["entries"] = entries
        if not add and not is_global and not entries and not data.get("inherits") and not any(v for k, v in data.items() if k not in ("entries", "inherits")):
            if manifest_path.is_file():
                manifest_path.unlink()
            return True
        _atomic_write_text(manifest_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", prefix=".skills-manifest-")
        return True

    def _all_known_manifests(self, workspaces: Sequence[WorkspaceNode]) -> List[pathlib.Path]:
        return [self.gemini_dir / "config" / "skills.json", *[p / ".agents" / "skills.json" for ws in workspaces for p in [pathlib.Path(ws["fullPath"]), *(sp for sp, _ in self._iter_workspace_subdirs(pathlib.Path(ws["fullPath"])))]]]

    def _normalize_agents(self, agents: Optional[Sequence[str]]) -> List[str]:
        out = list(dict.fromkeys(low for a in (agents or ()) if (low := str(a).strip().lower()) in VALID_AGENTS))
        return out or ["antigravity"]

    def _compute_desired_targets(self, slug: str, scopes: Dict[str, Any], agents: Sequence[str], workspaces: Sequence[WorkspaceNode]) -> Tuple[List[Dict[str, Any]], List[str]]:
        ws_by_id = {ws["id"]: ws for ws in workspaces}
        agent_set = set(self._normalize_agents(agents))
        targets, skipped, seen = [], [], set()

        def _add(scope: str, agent: str, lp: pathlib.Path, ws_id: str = "", ws_lbl: str = "", rel_dir: str = "", shared: bool = False, via_manifest: bool = False, via_copy: bool = False) -> None:
            key = (str(lp), via_manifest, via_copy, agent)
            if key not in seen:
                seen.add(key)
                targets.append({"scope": scope, "agent": agent, "linkPath": lp, "workspaceId": ws_id, "workspaceLabel": ws_lbl, "relDir": rel_dir, "sharedViaBridge": shared, "viaManifest": via_manifest, "viaCopy": via_copy})

        if bool(scopes.get("global")):
            g_a, g_c, g_x = self.global_agents_dir / "skills", self.home_dir / ".claude" / "skills", self.home_dir / ".codex" / "skills"
            if "antigravity" in agent_set:
                _add("global", "antigravity", self.gemini_dir / "config" / "skills.json", via_manifest=True)
            if "claude" in agent_set:
                if _is_bridged_dir(g_c, g_a):
                    _add("global", "claude", g_a / slug, shared=True)
                    skipped.append(f"{display_path(g_c, self.home_dir)} is a symlink bridge; mounted via ~/.agents/skills for Claude Code")
                else:
                    _add("global", "claude", g_c / slug)
            if "codex" in agent_set:
                _add("global", "codex", g_x / slug)

        def _add_scoped(scope: str, base: pathlib.Path, ws_id: str, ws_lbl: str, rel_dir: str = "") -> None:
            a_sk, c_sk = base / ".agents" / "skills", base / ".claude" / "skills"
            lbl = f"{ws_lbl}/{rel_dir}" if rel_dir else ws_lbl
            if "antigravity" in agent_set:
                _add(scope, "antigravity", a_sk / slug, ws_id, ws_lbl, rel_dir, via_copy=True)
                if "codex" in agent_set:
                    skipped.append(f"{lbl}: Codex shares the managed {'subdirectory' if rel_dir else 'workspace'} copy")
            elif "codex" in agent_set:
                _add(scope, "codex", a_sk / slug, ws_id, ws_lbl, rel_dir)
            if "claude" in agent_set:
                if _is_bridged_dir(c_sk, a_sk):
                    if "antigravity" in agent_set or "codex" in agent_set:
                        skipped.append(f"{lbl}: .claude/skills is bridged to .agents/skills")
                    else:
                        _add(scope, "claude", a_sk / slug, ws_id, ws_lbl, rel_dir, shared=True)
                else:
                    _add(scope, "claude", c_sk / slug, ws_id, ws_lbl, rel_dir)

        for wid in (scopes.get("workspaceIds") if isinstance(scopes.get("workspaceIds"), list) else ()):
            if (ws := ws_by_id.get(str(wid))) is None:
                skipped.append(f"Skipped unknown workspace: {wid}")
            else:
                _add_scoped("workspace", pathlib.Path(ws["fullPath"]), ws["id"], ws["label"])
        for sd in (scopes.get("subdirs") if isinstance(scopes.get("subdirs"), list) else ()):
            if not isinstance(sd, dict):
                continue
            wid, rel_dir = str(sd.get("workspaceId") or ""), str(sd.get("relDir") or "").strip().strip("/")
            if (ws := ws_by_id.get(wid)) is None:
                skipped.append(f"Skipped unknown workspace subdirectory: {wid}/{rel_dir}")
            else:
                _add_scoped("subdir", _validate_clean_rel_dir(pathlib.Path(ws["fullPath"]), rel_dir), ws["id"], ws["label"], rel_dir)
        return targets, skipped

    def _read_managed_marker(self, target_dir: pathlib.Path) -> Optional[Dict[str, Any]]:
        if target_dir.is_symlink() or not target_dir.is_dir():
            return None
        d = safe_load_json(target_dir / ".agent-lens-managed.json")
        if not d or d.get("managedBy") != "agent-lens":
            return None
        canon = str(d.get("canonicalPath") or d.get("sourcePath") or "").strip()
        return {**d, "canonicalPath": canon} if canon else dict(d)

    def _sync_managed_copy(self, canonical_dir: pathlib.Path, target_dir: pathlib.Path, slug: str, overwrite: bool = False, backup_root_dir: Optional[pathlib.Path] = None) -> Tuple[bool, Optional[str]]:
        canon_real = os.path.realpath(str(canonical_dir))
        local_mod = False
        if target_dir.exists() or target_dir.is_symlink():
            if target_dir.is_symlink():
                if not target_dir.exists():
                    target_dir.unlink()
                elif os.path.realpath(str(target_dir)) != canon_real and not overwrite:
                    return False, f"Skipped symlink pointing elsewhere: {display_path(target_dir, self.home_dir)}"
            else:
                marker = self._read_managed_marker(target_dir)
                if marker is None:
                    if not overwrite:
                        return False, f"Skipped unmanaged directory to avoid overwriting manual skill: {display_path(target_dir, self.home_dir)}"
                elif not (m_cp := str(marker.get("canonicalPath") or "").strip()) or os.path.realpath(m_cp) != canon_real:
                    if not overwrite:
                        return False, f"Skipped managed copy belonging to another skill: {display_path(target_dir, self.home_dir)}"
                else:
                    cur_sha, m_sha = compute_dir_sha256(target_dir), str(marker.get("contentSha256") or "")
                    if m_sha and cur_sha != m_sha:
                        local_mod = True
                        if not overwrite:
                            return True, f"Preserved locally modified workspace copy without overwriting: {display_path(target_dir, self.home_dir)}"
                    elif not overwrite and cur_sha == compute_dir_sha256(canonical_dir):
                        return True, None

        _ensure_parent_skills_dir(target_dir.parent)
        sp_parent = tempfile.mkdtemp(prefix=f".sync-{safe_slug(slug)}-", dir=str(target_dir.parent))
        sdir = pathlib.Path(sp_parent) / safe_slug(slug)
        sdir.mkdir(parents=True, exist_ok=True)
        try:
            for dp, dns, fns in os.walk(canon_real):
                dns[:] = sorted(d for d in dns if not d.startswith(".") and d not in _SUBDIR_SKIP_NAMES)
                rdir = os.path.relpath(dp, canon_real)
                for fn in sorted(fns):
                    if fn.startswith(".") or fn in (".agent-lens-source.json", ".agent-lens-managed.json", ".DS_Store"):
                        continue
                    dst = (sdir / fn) if rdir == "." else (sdir / rdir / fn)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(os.path.join(dp, fn), str(dst))
            if not (sdir / "SKILL.md").is_file():
                return False, f"Source skill is missing SKILL.md: {canonical_dir}"
            (sdir / ".agent-lens-managed.json").write_text(json.dumps({"managedBy": "agent-lens", "slug": slug, "canonicalPath": canon_real, "syncedAt": _utc_now(), "contentSha256": compute_dir_sha256(sdir)}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if target_dir.is_symlink():
                target_dir.unlink()
            elif target_dir.exists():
                if backup_root_dir is not None or local_mod:
                    bdir = backup_root_dir if backup_root_dir is not None else self._new_backup_dir(f"sync-{safe_slug(slug)}")
                    bdir.mkdir(parents=True, exist_ok=True)
                    bname = safe_slug(f"{target_dir.parent.parent.parent.name}-{slug}")
                    dst_bak, idx = bdir / bname, 2
                    while dst_bak.exists():
                        dst_bak, idx = bdir / f"{bname}-{idx}", idx + 1
                    shutil.move(str(target_dir), str(dst_bak))
                    (dst_bak / ".agent-lens-backup-origin.txt").write_text(str(target_dir) + "\n", encoding="utf-8")
                else:
                    shutil.move(str(target_dir), str(pathlib.Path(sp_parent) / "prev-copy"))
            shutil.move(str(sdir), str(target_dir))
            return True, None
        finally:
            shutil.rmtree(sp_parent, ignore_errors=True)

    def _remove_managed_copy(self, target_dir: pathlib.Path, canonical_real: str) -> bool:
        m = self._read_managed_marker(target_dir)
        if not m or not (m_cp := str(m.get("canonicalPath") or "").strip()) or os.path.realpath(m_cp) != canonical_real:
            return False
        shutil.rmtree(str(target_dir))
        global_roots = {
            os.path.realpath(str(self.global_agents_dir / "skills")),
            os.path.realpath(str(self.home_dir / ".codex" / "skills")),
            os.path.realpath(str(self.home_dir / ".claude" / "skills")),
        }
        try:
            if target_dir.parent.is_dir() and os.path.realpath(str(target_dir.parent)) not in global_roots and not any(target_dir.parent.iterdir()):
                target_dir.parent.rmdir()
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        return True

    def _find_all_managed_copies_for(self, canonical_real: str, workspaces: Sequence[WorkspaceNode]) -> List[pathlib.Path]:
        found, seen, seen_dirs = [], set(), set()
        scan_dirs: List[Tuple[pathlib.Path, bool]] = [
            (self.global_agents_dir / "skills", False),
            (self.home_dir / ".codex" / "skills", False),
            (self.home_dir / ".claude" / "skills", True),
        ]
        for ws in workspaces:
            wp = pathlib.Path(ws["fullPath"])
            for base in [wp, *(sp for sp, _ in self._iter_workspace_subdirs(wp))]:
                scan_dirs.append((base / ".agents" / "skills", True))
                scan_dirs.append((base / ".claude" / "skills", True))
        for sk_dir, skip_sym in scan_dirs:
            try:
                if (skip_sym and sk_dir.is_symlink()) or not sk_dir.is_dir():
                    continue
                dir_real = os.path.realpath(str(sk_dir))
                if dir_real in seen_dirs:
                    continue
                seen_dirs.add(dir_real)
                for e in sk_dir.iterdir():
                    if (
                        (m := self._read_managed_marker(e))
                        and (m_cp := str(m.get("canonicalPath") or "").strip())
                        and os.path.realpath(m_cp) == canonical_real
                        and str(e) not in seen
                    ):
                        seen.add(str(e))
                        found.append(e)
            except OSError:
                continue
        return found

    def _run_git_safe(self, cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(cwd), *args], capture_output=True, text=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}, timeout=self._get_settings().git_timeout_sec, check=False)

    def _inspect_workspace_git_ignore_subprocess(self, ws_path: pathlib.Path) -> Tuple[Dict[str, Any], Optional[pathlib.Path], Optional[pathlib.Path], bool]:
        default_res = {"isGitRepo": False, "agentsIgnored": True, "gitExcludePath": ""}
        try:
            rev = self._run_git_safe(ws_path, "rev-parse", "--is-inside-work-tree", "--git-path", "info/exclude", "--show-toplevel")
            lines = [ln.strip() for ln in (rev.stdout or "").splitlines() if ln.strip()]
            if rev.returncode != 0 or len(lines) < 2 or lines[0].lower() != "true":
                return default_res, None, None, True
            ep = pathlib.Path(lines[1])
            ep = ep if ep.is_absolute() else (ws_path / ep).resolve()
            tgi = pathlib.Path(lines[2]) / ".gitignore" if len(lines) >= 3 else None
            chk = self._run_git_safe(ws_path, "check-ignore", "-q", ".agents/skills/__agent_lens_probe__/SKILL.md")
            return {"isGitRepo": True, "agentsIgnored": chk.returncode == 0, "gitExcludePath": display_path(ep, self.home_dir)}, ep, tgi, True
        except (OSError, subprocess.SubprocessError):
            return default_res, None, None, False

    def _inspect_workspace_git_ignore(self, ws_path: pathlib.Path) -> Dict[str, Any]:
        default_res = {"isGitRepo": False, "agentsIgnored": True, "gitExcludePath": ""}
        try:
            if not ws_path.is_dir():
                return default_res
            # Respect monkeypatched or subclass-overridden `_run_git_safe` hooks verbatim
            if getattr(self._run_git_safe, "__func__", None) is not _ORIG_RUN_GIT_SAFE:
                ck = (os.path.realpath(str(ws_path)), str(self.home_dir))
                base_sigs = (_stat_sig(ws_path / ".gitignore"), _stat_sig(ws_path / ".agents" / ".gitignore"), _stat_sig(ws_path / ".git"), _stat_sig(_resolve_local_git_exclude_path(ws_path)))
                with _GIT_IGNORE_LOCK:
                    cached = _GIT_IGNORE_CACHE.get(ck)
                if cached is not None:
                    csig, cex, ctgi, cres = cached
                    if (*base_sigs, _stat_sig(pathlib.Path(cex)) if cex else None, _stat_sig(pathlib.Path(ctgi)) if ctgi else None) == csig:
                        return dict(cres)
                res, ep, tgi, ok = self._inspect_workspace_git_ignore_subprocess(ws_path)
                if ok:
                    with _GIT_IGNORE_LOCK:
                        _GIT_IGNORE_CACHE[ck] = ((*base_sigs, _stat_sig(ep), _stat_sig(tgi)), str(ep) if ep else "", str(tgi) if tgi else "", dict(res))
                return res
            res_map, _ = self._inspect_workspaces_git_ignore_batch([ws_path])
            return dict(res_map.get(str(ws_path), default_res))
        except (OSError, subprocess.SubprocessError):
            return default_res

    def _inspect_workspaces_git_ignore_batch(
        self,
        ws_paths: Sequence[pathlib.Path],
    ) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Batch read-only git-ignore inspection with 0 common-case git subprocesses & parse_cache."""
        default_res = {"isGitRepo": False, "agentsIgnored": True, "gitExcludePath": ""}
        results: Dict[str, Dict[str, Any]] = {}
        all_watched: List[str] = []
        if not ws_paths:
            return results, all_watched

        # If _run_git_safe is overridden/mocked, delegate per workspace to respect the hook
        if getattr(self._run_git_safe, "__func__", None) is not _ORIG_RUN_GIT_SAFE:
            for wp in ws_paths:
                results[str(wp)] = self._inspect_workspace_git_ignore(wp)
            return results, all_watched

        env_sig = _git_env_sig()
        home_str = str(self.home_dir)
        valid_items: List[Tuple[pathlib.Path, str, str, Tuple[str, str, str], str]] = []
        for wp in ws_paths:
            wp_str = str(wp)
            try:
                if not wp.is_dir():
                    results[wp_str] = dict(default_res)
                    continue
                real_str = os.path.realpath(wp_str)
            except OSError:
                results[wp_str] = dict(default_res)
                continue
            mem_key = (real_str, home_str, env_sig)
            pc_key = hashlib.sha256(f"{real_str}|{home_str}|{env_sig}".encode("utf-8")).hexdigest()[:32]
            valid_items.append((wp, wp_str, real_str, mem_key, pc_key))

        # 1. Check in-memory stat-validated cache using ONE batched stat call
        mem_cands: List[Tuple[Tuple[pathlib.Path, str, str, Tuple[str, str, str], str], Tuple[Tuple[str, int, int], ...], Dict[str, Any]]] = []
        need_pc: List[Tuple[pathlib.Path, str, str, Tuple[str, str, str], str]] = []
        with _GIT_IGNORE_LOCK:
            for item in valid_items:
                hit = _GIT_IGNORE_DIRECT_CACHE.get(item[3])
                if hit is not None:
                    mem_cands.append((item, hit[0], hit[1]))
                else:
                    need_pc.append(item)
        if mem_cands:
            u_paths = [p for _, w_sig, _ in mem_cands for p, _, _, _ in w_sig]
            cur_map = batch_stat_map(u_paths, home_dir=self.home_dir)
            for item, w_sig, res_d in mem_cands:
                ok = True
                for p, mt, sz, md in w_sig:
                    c = cur_map.get(p)
                    if c is None or c[0] != mt or c[1] != sz or c[2] != md:
                        ok = False
                        break
                if ok:
                    results[item[1]] = dict(res_d)
                    all_watched.extend(t[0] for t in w_sig)
                else:
                    need_pc.append(item)

        if not need_pc:
            return results, all_watched

        # 2. Batch-fetch misses from parse_cache (`git_ignore_v1`) & verify in ONE batched stat call
        pc_req = [(it[4], "v2") for it in need_pc]
        pc_hits = parse_cache_get_many_compat(self.home_dir, "git_ignore_v1", "2", pc_req)
        pc_cands: List[Tuple[Tuple[pathlib.Path, str, str, Tuple[str, str, str], str], Tuple[Tuple[str, int, int, int], ...], Dict[str, Any]]] = []
        still_miss: List[Tuple[pathlib.Path, str, str, Tuple[str, str, str], str]] = []
        for item in need_pc:
            pc_ent = pc_hits.get(item[4])
            if isinstance(pc_ent, dict) and isinstance(pc_ent.get("res"), dict):
                w_sig = _deserialize_inv_watched(pc_ent.get("watched"))
                if w_sig is not None:
                    pc_cands.append((item, w_sig, dict(pc_ent["res"])))
                    continue
            still_miss.append(item)
        if pc_cands:
            u_paths = [p for _, w_sig, _ in pc_cands for p, _, _, _ in w_sig]
            cur_map = batch_stat_map(u_paths, home_dir=self.home_dir)
            for item, w_sig, res_d in pc_cands:
                ok = True
                for p, mt, sz, md in w_sig:
                    c = cur_map.get(p)
                    if c is None or c[0] != mt or c[1] != sz or c[2] != md:
                        ok = False
                        break
                if ok:
                    results[item[1]] = res_d
                    all_watched.extend(t[0] for t in w_sig)
                    with _GIT_IGNORE_LOCK:
                        if len(_GIT_IGNORE_DIRECT_CACHE) >= _MAX_GIT_IGNORE_DIRECT_CACHE:
                            _GIT_IGNORE_DIRECT_CACHE.clear()
                        _GIT_IGNORE_DIRECT_CACHE[item[3]] = (w_sig, dict(res_d))
                else:
                    still_miss.append(item)

        if not still_miss:
            return results, all_watched

        # 3. Direct read-only evaluation (0 subprocesses for unambiguous repos)
        global_cfg = _read_global_git_ignore_config()
        ambiguous: List[Tuple[pathlib.Path, str, str, Tuple[str, str, str], str]] = []
        pc_puts: List[Tuple[str, str, Any]] = []

        for item in still_miss:
            wp, wp_str, real_str, mem_key, pc_key = item
            direct_res, w_paths = _git_ignore_direct_eval(wp, self.home_dir, global_cfg)
            if direct_res is not None:
                dedup_w = list(dict.fromkeys(w_paths))
                w_sig = prune_redundant_missing_watched(batch_stat_sigs(dedup_w, home_dir=self.home_dir))
                results[wp_str] = dict(direct_res)
                all_watched.extend(t[0] for t in w_sig)
                with _GIT_IGNORE_LOCK:
                    if len(_GIT_IGNORE_DIRECT_CACHE) >= _MAX_GIT_IGNORE_DIRECT_CACHE:
                        _GIT_IGNORE_DIRECT_CACHE.clear()
                    _GIT_IGNORE_DIRECT_CACHE[mem_key] = (w_sig, dict(direct_res))
                pc_puts.append((pc_key, "v2", {"watched": [list(t) for t in w_sig], "res": direct_res}))
            else:
                ambiguous.append(item)

        # 4. Bounded parallel git fallback ONLY for ambiguous/negated/complex workspaces
        if ambiguous:
            g_watched = global_cfg[3]
            if len(ambiguous) == 1:
                wp, wp_str, _, mem_key, pc_key = ambiguous[0]
                res, ep, tgi, ok = self._inspect_workspace_git_ignore_subprocess(wp)
                results[wp_str] = dict(res)
                if ok:
                    dedup_w = _run_git_safe_fallback_collect_watched(wp, ep, tgi, g_watched)
                    w_sig = batch_stat_sigs(dedup_w, home_dir=self.home_dir)
                    all_watched.extend(dedup_w)
                    with _GIT_IGNORE_LOCK:
                        if len(_GIT_IGNORE_DIRECT_CACHE) >= _MAX_GIT_IGNORE_DIRECT_CACHE:
                            _GIT_IGNORE_DIRECT_CACHE.clear()
                        _GIT_IGNORE_DIRECT_CACHE[mem_key] = (w_sig, dict(res))
                    pc_puts.append((pc_key, "v2", {"watched": [list(t) for t in w_sig], "res": res}))
            else:
                max_workers = min(8, len(ambiguous))
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                    fut_map = {
                        pool.submit(self._inspect_workspace_git_ignore_subprocess, item[0]): item
                        for item in ambiguous
                    }
                    for fut in concurrent.futures.as_completed(fut_map):
                        wp, wp_str, _, mem_key, pc_key = fut_map[fut]
                        res, ep, tgi, ok = fut.result()
                        results[wp_str] = dict(res)
                        if ok:
                            dedup_w = _run_git_safe_fallback_collect_watched(wp, ep, tgi, g_watched)
                            w_sig = batch_stat_sigs(dedup_w, home_dir=self.home_dir)
                            all_watched.extend(dedup_w)
                            with _GIT_IGNORE_LOCK:
                                if len(_GIT_IGNORE_DIRECT_CACHE) >= _MAX_GIT_IGNORE_DIRECT_CACHE:
                                    _GIT_IGNORE_DIRECT_CACHE.clear()
                                _GIT_IGNORE_DIRECT_CACHE[mem_key] = (w_sig, dict(res))
                            pc_puts.append((pc_key, "v2", {"watched": [list(t) for t in w_sig], "res": res}))

        if pc_puts:
            parse_cache_put_many_compat(self.home_dir, "git_ignore_v1", "2", pc_puts)
        return results, all_watched

    def _inspect_link_git_state(self, link_path: pathlib.Path) -> Dict[str, Any]:
        default_res = {"isGitRepo": False, "ignoredOrTracked": True, "pattern": "", "toplevel": None, "excludePath": None}
        try:
            anchor = link_path
            while not anchor.exists() and anchor != anchor.parent:
                anchor = anchor.parent
            if not anchor.is_dir():
                anchor = anchor.parent
            if not anchor.is_dir():
                return default_res
            rev = self._run_git_safe(anchor, "rev-parse", "--is-inside-work-tree", "--show-toplevel", "--git-path", "info/exclude")
            lines = [ln.strip() for ln in (rev.stdout or "").splitlines() if ln.strip()]
            if rev.returncode != 0 or len(lines) < 3 or lines[0].lower() != "true":
                return default_res
            top = pathlib.Path(os.path.realpath(lines[1]))
            ep = pathlib.Path(lines[2])
            ep = ep if ep.is_absolute() else (anchor / ep).resolve()
            rel_posix = (pathlib.Path(os.path.realpath(str(link_path.parent))) / link_path.name).relative_to(top).as_posix().strip("/")
            if not rel_posix or ".." in rel_posix.split("/"):
                return default_res
            if (ls_r := self._run_git_safe(top, "ls-files", "--", rel_posix)).returncode == 0 and (ls_r.stdout or "").strip():
                return {"isGitRepo": True, "ignoredOrTracked": True, "pattern": "", "toplevel": top, "excludePath": ep}
            is_dir = link_path.is_dir() and not link_path.is_symlink()
            chk = self._run_git_safe(top, "check-ignore", "-q", f"{rel_posix}/SKILL.md" if is_dir else rel_posix)
            return {"isGitRepo": True, "ignoredOrTracked": chk.returncode == 0, "pattern": f"/{rel_posix}/" if is_dir else f"/{rel_posix}", "toplevel": top, "excludePath": ep}
        except (ValueError, OSError, subprocess.SubprocessError):
            return default_res

    def _ensure_git_info_exclude_for_link(self, link_path: pathlib.Path) -> Tuple[bool, Optional[str]]:
        st = self._inspect_link_git_state(link_path)
        if not st["isGitRepo"] or st["ignoredOrTracked"] or not st["pattern"]:
            return False, None
        ep, top, pat = st["excludePath"], st["toplevel"], st["pattern"]
        if "\x00" in str(ep) or ep.name != "exclude" or ep.parent.name != "info":
            return False, None
        try:
            existing = ep.read_text(encoding="utf-8", errors="replace") if ep.is_file() else ""
            existing_pats = {ln.strip() for ln in existing.splitlines() if ln.strip() and not ln.strip().startswith("#")}
            if pat in existing_pats or pat.rstrip("/") in existing_pats:
                return False, None
            if ep.is_file():
                bdir = self._new_backup_dir(f"git-exclude-{safe_slug(top.name)}")
                shutil.copy2(str(ep), str(bdir / "exclude"))
                (bdir / "origin-path.txt").write_text(str(ep) + "\n", encoding="utf-8")
            prefix = existing if (not existing or existing.endswith("\n")) else existing + "\n"
            _atomic_write_text(ep, f"{prefix}# Added by Backread (local only)\n{pat}\n", prefix=".exclude-", copy_mode_from=ep)
            clear_git_ignore_cache()
            return True, str(ep)
        except OSError:
            return False, None

    def _reconcile_git_exclude_for_mounts(self, applied_mounts: Sequence[Dict[str, Any]], workspaces: Sequence[WorkspaceNode], exclude_in_git_info: bool) -> Tuple[List[str], List[Dict[str, str]]]:
        ws_by_id = {ws["id"]: ws for ws in workspaces}
        applied_lbls, seen_a, warns, seen_w = [], set(), [], set()
        for m in applied_mounts:
            if m.get("scope") not in ("workspace", "subdir") or m.get("sharedViaBridge") or not (ls := str(m.get("linkPath") or "").strip()):
                continue
            ws_id = str(m.get("workspaceId") or "")
            ws = ws_by_id.get(ws_id)
            lbl, lp = str(m.get("workspaceLabel") or (ws["label"] if ws else ws_id)), pathlib.Path(ls)
            st = self._inspect_link_git_state(lp)
            if not st["isGitRepo"] or st["ignoredOrTracked"]:
                continue
            if exclude_in_git_info:
                if self._ensure_git_info_exclude_for_link(lp)[0]:
                    if lbl not in seen_a:
                        seen_a.add(lbl)
                        applied_lbls.append(lbl)
                    continue
                if self._inspect_link_git_state(lp)["ignoredOrTracked"]:
                    continue
            wk = f"{ws_id}:{st.get('pattern') or ls}"
            if wk not in seen_w:
                seen_w.add(wk)
                warns.append({"workspaceId": ws_id, "workspaceLabel": lbl, "relPath": str(ws["relPath"] if ws else "")})
        return applied_lbls, warns

    def _apply_symlink(self, link_path: pathlib.Path, canonical_dir: pathlib.Path, overwrite: bool = False) -> Tuple[bool, Optional[str]]:
        canon_real = os.path.realpath(str(canonical_dir))
        _ensure_parent_skills_dir(link_path.parent)
        if link_path.is_symlink():
            if not link_path.exists():
                link_path.unlink()
            else:
                try:
                    cur_real = os.path.realpath(str(link_path))
                except OSError:
                    cur_real = ""
                if cur_real == canon_real:
                    return True, None
                if not overwrite:
                    return False, f"Skipped existing symlink pointing elsewhere: {display_path(link_path, self.home_dir)}"
                link_path.unlink()
        elif link_path.exists():
            m = self._read_managed_marker(link_path)
            if m and (m_cp := str(m.get("canonicalPath") or "").strip()) and os.path.realpath(m_cp) == canon_real:
                shutil.rmtree(str(link_path))
            else:
                return False, f"Skipped non-symlink directory to avoid overwriting user files: {display_path(link_path, self.home_dir)}"
        os.symlink(str(canonical_dir), str(link_path))
        return True, None

    def _project_targets(self, desired_targets: Sequence[Dict[str, Any]], canon_dir: pathlib.Path, manifest_slug: str, eff_slug: str, *, overwrite: bool) -> Tuple[List[Dict[str, Any]], List[str]]:
        applied, notes = [], []
        canon_parent = str(pathlib.Path(os.path.realpath(str(canon_dir))).parent)
        for t in desired_targets:
            rec_base = {"scope": t["scope"], "workspaceId": t["workspaceId"], "workspaceLabel": t["workspaceLabel"], "relDir": t["relDir"], "agent": t["agent"], "linkPath": str(t["linkPath"])}
            if t.get("viaManifest"):
                self._update_skills_manifest(t["linkPath"], canon_parent, manifest_slug, add=True)
                applied.append({**rec_base, "sharedViaBridge": False, "viaManifest": True, "viaCopy": False})
            elif t.get("viaCopy"):
                ok_cp, note = self._sync_managed_copy(canon_dir, t["linkPath"], eff_slug, overwrite=overwrite)
                if ok_cp:
                    applied.append({**rec_base, "sharedViaBridge": False, "viaManifest": False, "viaCopy": True})
                if note:
                    notes.append(note)
            else:
                ok_lnk, note = self._apply_symlink(t["linkPath"], canon_dir, overwrite=overwrite)
                if ok_lnk:
                    applied.append({**rec_base, "sharedViaBridge": t["sharedViaBridge"], "viaManifest": False, "viaCopy": False})
                elif note:
                    notes.append(note)
        return applied, notes

    def _write_staged_files(self, staging_dir: pathlib.Path, files: Sequence[Dict[str, Any]], skill_text: str) -> None:
        for f in files:
            out_f = staging_dir.joinpath(*_safe_rel_path(f["path"]).parts)
            out_f.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(f.get("bytes"), (bytes, bytearray)):
                raw_b = bytes(f["bytes"])
                if len(raw_b) > MAX_DOWNLOAD_FILE_BYTES:
                    raise RuntimeError(f"File exceeds 5 MB safety limit: {f['path']}")
                out_f.write_bytes(raw_b)
            elif f["path"].lower() == "skill.md":
                out_f.write_text(skill_text, encoding="utf-8")
            elif f.get("localFile"):
                shutil.copy2(f["localFile"], str(out_f))
            elif f.get("downloadUrl"):
                st_f, b_f, _ = self.http_fetcher(str(f["downloadUrl"]), {"User-Agent": "agent-lens/2.0"})
                if st_f in (401, 403):
                    raise PermissionError(_AUTH_URL_ERROR_MSG)
                if st_f != 200:
                    raise RuntimeError(f"Failed to download file ({st_f}): {f['path']}")
                if len(b_f) > MAX_DOWNLOAD_FILE_BYTES:
                    raise RuntimeError(f"File exceeds 5 MB safety limit: {f['path']}")
                out_f.write_bytes(b_f)

    def _install_prepared_skill(self, item: Dict[str, Any], scopes: Dict[str, Any], agents: Optional[Sequence[str]], workspaces: Sequence[WorkspaceNode], overwrite: bool = False, exclude_in_git_info: bool = False) -> Dict[str, Any]:
        slug, source_kind, norm_source, extra = item["slug"], item["sourceKind"], item["normalizedSource"], (item.get("sidecarExtra") or {})
        desired, skipped = self._compute_desired_targets(slug, scopes or {}, agents or ["antigravity"], workspaces)
        dest_dir = self.store_dir / slug
        if dest_dir.exists() and not overwrite:
            return {"ok": False, "slug": slug, "subpath": item.get("subpath", ""), "error": f"{slug} already exists in the skill store. Check 'Overwrite existing copy' to replace it."}

        self.store_dir.mkdir(parents=True, exist_ok=True)
        sp_parent = tempfile.mkdtemp(prefix=f".staging-{slug}-", dir=str(self.store_dir))
        sdir, backup_str = pathlib.Path(sp_parent) / slug, ""
        sdir.mkdir(parents=True, exist_ok=True)
        try:
            self._write_staged_files(sdir, item["files"], item["skillText"])
            if not (sdir / "SKILL.md").is_file():
                raise RuntimeError("Validation failed: installed directory is missing SKILL.md")
            now_iso = _utc_now()
            prev_sc = self._read_sidecar_dict(dest_dir) if dest_dir.exists() else {}
            cinfo = self.fetch_github_latest_commit(str(extra.get("owner") or ""), str(extra.get("repo") or ""), str(extra.get("ref") or ""), str(extra.get("subpath") or "")) if source_kind == "github" else {}
            sidecar = {
                "source": norm_source, "kind": source_kind,
                "owner": str(extra.get("owner") or "") if source_kind == "github" else "",
                "repo": str(extra.get("repo") or "") if source_kind == "github" else "",
                "ref": str(extra.get("ref") or "") if source_kind == "github" else "",
                "subpath": str(extra.get("subpath") or ""), "installedAt": prev_sc.get("installedAt") or now_iso,
                "updatedAt": now_iso, "contentSha256": compute_dir_sha256(sdir),
                "remoteCommitSha": cinfo.get("remoteCommitSha", ""), "remoteCommitDate": cinfo.get("remoteCommitDate", ""), "remoteCommitMessage": cinfo.get("remoteCommitMessage", ""),
            }
            (sdir / ".agent-lens-source.json").write_text(json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if dest_dir.exists():
                bdir = self._new_backup_dir(f"install-{slug}")
                shutil.move(str(dest_dir), str(bdir / slug))
                backup_str = str(bdir)
            shutil.move(str(sdir), str(dest_dir))
        finally:
            shutil.rmtree(sp_parent, ignore_errors=True)

        applied, p_notes = self._project_targets(desired, dest_dir, slug, slug, overwrite=overwrite)
        skipped.extend(p_notes)
        dest_real = os.path.realpath(str(dest_dir))
        dest_parent = str(pathlib.Path(dest_real).parent)
        g_m_real = os.path.realpath(str(self.gemini_dir / "config" / "skills.json"))
        for mp in self._all_known_manifests(workspaces):
            if mp.is_file() and os.path.realpath(str(mp)) != g_m_real:
                self._update_skills_manifest(mp, dest_parent, slug, add=False)
        desired_copies = {str(t["linkPath"]) for t in desired if t.get("viaCopy")}
        for cp in self._find_all_managed_copies_for(dest_real, workspaces):
            if str(cp) not in desired_copies:
                self._remove_managed_copy(cp, dest_real)
        desired_symlinks = {str(t["linkPath"]) for t in desired if not t.get("viaManifest") and not t.get("viaCopy")}
        for lnk in self._find_all_symlinks_to(dest_real, workspaces):
            if str(lnk) not in desired_symlinks and lnk.is_symlink() and os.path.realpath(str(lnk)) == dest_real:
                lnk.unlink()
        ge_applied, ge_warns = self._reconcile_git_exclude_for_mounts(applied, workspaces, exclude_in_git_info)
        invalidate_manage_inventory_cache()
        return {"ok": True, "slug": slug, "subpath": item.get("subpath", ""), "storePath": str(dest_dir), "appliedMounts": applied, "skippedNotes": skipped, "backupDir": backup_str, "gitExcludeApplied": ge_applied, "gitUnignoredWarnings": ge_warns}

    def install_skill(self, raw_source: str, scopes: Dict[str, Any], agents: Optional[Sequence[str]], workspaces: Sequence[WorkspaceNode], overwrite: bool = False, exclude_in_git_info: bool = False, upload_token: Optional[str] = None, selected_subpaths: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        try:
            clean_sel: Optional[List[str]] = None
            if selected_subpaths is not None:
                clean_sel = list(dict.fromkeys(str(s).strip() for s in selected_subpaths if isinstance(s, str)))
                if not clean_sel:
                    return {"ok": False, "error": "Select at least one skill to install."}
            disc = self._discover_source(raw_source, upload_token=upload_token, filter_subpaths=clean_sel)
            if disc["mode"] == "collection" and clean_sel is None:
                return {"ok": False, "error": f"Source contains {len(disc['items'])} skills; preview and select which skills to install first."}
            if disc["mode"] == "single" and (clean_sel is None or len(clean_sel) == 1):
                it = disc["items"][0]
                if clean_sel is not None and clean_sel[0] not in {it.get("subpath", ""), disc.get("selectedSubpath", ""), ""}:
                    return {"ok": False, "error": f"Specified skill subdirectory not found: {clean_sel[0]}"}
                res = self._install_prepared_skill(it, scopes, agents, workspaces, overwrite=overwrite, exclude_in_git_info=exclude_in_git_info)
                res.pop("subpath", None)
                return res

            results, slugs, errs, bdirs, all_mounts, all_notes, all_ge, all_gw = [], [], [], [], [], [], [], []
            seen_notes, seen_ge, seen_gw, first_store = set(), set(), set(), ""
            for it in disc["items"]:
                try:
                    r = self._install_prepared_skill(it, scopes, agents, workspaces, overwrite=overwrite, exclude_in_git_info=exclude_in_git_info)
                except (ValueError, FileNotFoundError, PermissionError, RuntimeError, OSError) as exc:
                    r = {"ok": False, "slug": it.get("slug", ""), "subpath": it.get("subpath", ""), "error": str(exc)}
                ir = {k: r.get(k, d) for k, d in (("ok", False), ("slug", it.get("slug", "")), ("storePath", ""), ("appliedMounts", []), ("skippedNotes", []), ("backupDir", ""), ("error", ""))}
                ir["ok"], ir["subpath"] = bool(ir["ok"]), str(it.get("subpath") or "")
                results.append(ir)
                if ir["ok"]:
                    slugs.append(ir["slug"])
                    first_store = first_store or ir["storePath"]
                    if ir["backupDir"] and ir["backupDir"] not in bdirs:
                        bdirs.append(ir["backupDir"])
                    all_mounts.extend(ir["appliedMounts"])
                    for n in ir["skippedNotes"]:
                        if n not in seen_notes:
                            seen_notes.add(n)
                            all_notes.append(n)
                    for g in r.get("gitExcludeApplied") or ():
                        if g not in seen_ge:
                            seen_ge.add(g)
                            all_ge.append(g)
                    for w in r.get("gitUnignoredWarnings") or ():
                        if (wk := str(w.get("workspaceId") or w.get("workspaceLabel") or "")) and wk not in seen_gw:
                            seen_gw.add(wk)
                            all_gw.append(w)
                else:
                    errs.append(f"{ir['slug'] or ir['subpath'] or 'skill'}: {ir['error'] or 'Install failed'}")
            return {
                "ok": len(slugs) > 0, "batch": True, "slug": slugs[0] if slugs else "", "storePath": first_store,
                "installedSlugs": slugs, "results": results, "errors": errs, "backupDir": bdirs[0] if bdirs else "",
                "backupDirs": bdirs, "appliedMounts": all_mounts, "skippedNotes": all_notes,
                "gitExcludeApplied": all_ge, "gitUnignoredWarnings": all_gw,
                **({"error": "；".join(errs)} if not slugs and errs else {}),
            }
        except (ValueError, FileNotFoundError, PermissionError, RuntimeError, OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": str(exc)}

    def _validate_canonical_skill_dir(self, canonical_path: str, workspaces: Sequence[WorkspaceNode] = ()) -> pathlib.Path:
        if not canonical_path or "\x00" in canonical_path:
            raise ValueError("Invalid skill path.")
        real_str = os.path.realpath(canonical_path)
        real_p = pathlib.Path(real_str)
        if not real_p.is_dir() or not (real_p / "SKILL.md").is_file():
            raise FileNotFoundError(f"Invalid skill directory or missing SKILL.md: {canonical_path}")
        allowed = [
            os.path.realpath(str(p)) for p in (
                self.store_dir, self.global_agents_dir / "skills", self.home_dir / ".codex" / "skills",
                self.home_dir / ".claude" / "skills", self.code_root,
                *(ws["fullPath"] for ws in workspaces if ws.get("fullPath")), *self._discover_local_skill_roots(workspaces),
            )
        ]
        if not any(_is_within(real_str, b) for b in allowed):
            raise PermissionError(f"Skill path is outside allowed managed directories: {canonical_path}")
        return real_p

    def _find_all_symlinks_to(self, canonical_real: str, workspaces: Sequence[WorkspaceNode]) -> List[pathlib.Path]:
        found, seen = [], set()
        dirs = [
            (self.global_agents_dir / "skills", False), (self.home_dir / ".codex" / "skills", False), (self.home_dir / ".claude" / "skills", True),
            *[pair for ws in workspaces for b in [pathlib.Path(ws["fullPath"]), *(sp for sp, _ in self._iter_workspace_subdirs(pathlib.Path(ws["fullPath"])))] for pair in ((b / ".agents" / "skills", False), (b / ".claude" / "skills", True))],
        ]
        for sk_dir, skip_sym in dirs:
            try:
                if (skip_sym and sk_dir.is_symlink()) or not sk_dir.is_dir():
                    continue
                for e in sk_dir.iterdir():
                    if e.is_symlink():
                        try:
                            if os.path.realpath(str(e)) == canonical_real and str(e) not in seen:
                                seen.add(str(e))
                                found.append(e)
                        except OSError:
                            continue
            except OSError:
                continue
        return found

    def update_skill_mounts(self, canonical_path: str, slug: str, scopes: Dict[str, Any], agents: Optional[Sequence[str]], workspaces: Sequence[WorkspaceNode], exclude_in_git_info: bool = False) -> Dict[str, Any]:
        try:
            canon_dir = self._validate_canonical_skill_dir(canonical_path, workspaces=workspaces)
            canon_real, eff_slug = os.path.realpath(str(canon_dir)), safe_slug(slug or canon_dir.name)
            canon_parent = str(pathlib.Path(canon_real).parent)
            desired, skipped = self._compute_desired_targets(eff_slug, scopes or {}, agents or ["antigravity"], workspaces)
            des_m = {os.path.realpath(str(t["linkPath"])) for t in desired if t.get("viaManifest")}
            des_c = {str(t["linkPath"]) for t in desired if t.get("viaCopy")}
            des_s = {str(t["linkPath"]) for t in desired if not t.get("viaManifest") and not t.get("viaCopy")}

            removed = []
            for mp in self._all_known_manifests(workspaces):
                if mp.is_file() and os.path.realpath(str(mp)) not in des_m and self._update_skills_manifest(mp, canon_parent, canon_dir.name, add=False):
                    removed.append(str(mp))
            for cp in self._find_all_managed_copies_for(canon_real, workspaces):
                if str(cp) not in des_c and self._remove_managed_copy(cp, canon_real):
                    removed.append(str(cp))
            for lnk in self._find_all_symlinks_to(canon_real, workspaces):
                if str(lnk) not in des_s and lnk.is_symlink() and os.path.realpath(str(lnk)) == canon_real:
                    lnk.unlink()
                    removed.append(str(lnk))

            applied, p_notes = self._project_targets(desired, canon_dir, canon_dir.name, eff_slug, overwrite=False)
            skipped.extend(p_notes)
            ge_applied, ge_warns = self._reconcile_git_exclude_for_mounts(applied, workspaces, exclude_in_git_info)
            invalidate_manage_inventory_cache()
            return {"ok": True, "appliedMounts": applied, "removedMounts": removed, "skippedNotes": skipped, "gitExcludeApplied": ge_applied, "gitUnignoredWarnings": ge_warns}
        except (ValueError, FileNotFoundError, PermissionError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def sync_managed_copies(self, canonical_path: str, slug: str, workspaces: Sequence[WorkspaceNode]) -> Dict[str, Any]:
        try:
            canon_dir = self._validate_canonical_skill_dir(canonical_path, workspaces=workspaces)
            canon_real, eff_slug = os.path.realpath(str(canon_dir)), safe_slug(slug or canon_dir.name)
            store_real, copies, canon_sha = os.path.realpath(str(self.store_dir)), self._find_all_managed_copies_for(canon_real, workspaces), compute_dir_sha256(canon_dir)
            bdir = self._new_backup_dir(f"sync-{eff_slug}") if any(compute_dir_sha256(cp) != canon_sha for cp in copies) else None
            if _is_within(canon_real, store_real) and canon_real != store_real and (sp := canon_dir / ".agent-lens-source.json").is_file():
                try:
                    sc = self._read_sidecar_dict(canon_dir)
                    sc["localContentSha256"] = canon_sha
                    _atomic_write_text(sp, json.dumps(sc, ensure_ascii=False, indent=2) + "\n", prefix=".source-")
                except OSError as exc:
                    _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
            synced, notes = [], []
            for cp in copies:
                try:
                    ok_cp, note = self._sync_managed_copy(canon_dir, cp, eff_slug, overwrite=True, backup_root_dir=bdir)
                    if ok_cp:
                        synced.append(str(cp))
                    elif note:
                        notes.append(note)
                except OSError as exc:
                    notes.append(f"Sync failed ({display_path(cp, self.home_dir)}): {exc}")
            invalidate_manage_inventory_cache()
            return {"ok": True, "slug": eff_slug, "syncedCopies": synced, "skippedNotes": notes, "backupDir": str(bdir) if bdir else ""}
        except (ValueError, FileNotFoundError, PermissionError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def uninstall_skill(self, canonical_path: str, slug: str, remove_store: bool, workspaces: Sequence[WorkspaceNode]) -> Dict[str, Any]:
        try:
            canon_dir = self._validate_canonical_skill_dir(canonical_path, workspaces=workspaces)
            canon_real, eff_slug = os.path.realpath(str(canon_dir)), safe_slug(slug or canon_dir.name)
            canon_parent = str(pathlib.Path(canon_real).parent)
            removed = [str(mp) for mp in self._all_known_manifests(workspaces) if mp.is_file() and self._update_skills_manifest(mp, canon_parent, canon_dir.name, add=False)]
            removed.extend(str(cp) for cp in self._find_all_managed_copies_for(canon_real, workspaces) if self._remove_managed_copy(cp, canon_real))
            for lnk in self._find_all_symlinks_to(canon_real, workspaces):
                if lnk.is_symlink() and os.path.realpath(str(lnk)) == canon_real:
                    lnk.unlink()
                    removed.append(str(lnk))
            backup_str = ""
            if remove_store:
                store_real = os.path.realpath(str(self.store_dir))
                if _is_within(canon_real, store_real) and canon_real != store_real:
                    bdir = self._new_backup_dir(f"uninstall-{eff_slug}")
                    shutil.move(str(canon_dir), str(bdir / f"uninstalled-{eff_slug}"))
                    backup_str = str(bdir)
                else:
                    invalidate_manage_inventory_cache()
                    return {"ok": True, "removedMounts": removed, "backupDir": "", "note": "Skill lives in an external source repo; all mounts removed while keeping the source directory intact."}
            invalidate_manage_inventory_cache()
            return {"ok": True, "removedMounts": removed, "backupDir": backup_str}
        except (ValueError, FileNotFoundError, PermissionError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def save_hook(self, payload: Dict[str, Any], workspaces: Sequence[WorkspaceNode]) -> Tuple[int, Dict[str, Any]]:
        command = payload.get("command")
        if payload.get("confirmed") is not True or not isinstance(command, str) or not command.strip() or "\x00" in command or len(command.encode()) > 32768:
            return 400, {"ok": False, "error": "invalid_hook"}
        roots = [None, *(pathlib.Path(ws["fullPath"]) for ws in workspaces)]
        target = next((p for root in roots for p, _ in hook_files(self.home_dir, self.gemini_dir, root)
                       if str(p) == payload.get("path") and direct_config_path(p, root or self.home_dir)), None)
        if target is None or not target.is_file() or not os.access(target, os.W_OK):
            return 403, {"ok": False, "error": "hook_read_only"}
        with _CONFIG_WRITE_LOCK:
            try:
                original = target.read_bytes()
                data = json.loads(original)
                for location, name, event, matcher, previous in hook_entries(data, target.parent.name == ".agents"):
                    if location != payload.get("location"):
                        continue
                    if not previous or previous != payload.get("previous") or previous != scrub_sensitive_text(previous) or (
                        name, event, matcher
                    ) != (payload.get("name"), payload.get("eventName"), payload.get("matcher", "")):
                        break
                    node = data
                    for key in location[:-1]:
                        node = node[key]
                    node[location[-1]] = command
                    updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
                    backup = self._new_backup_dir("hook") / target.name
                    shutil.copy2(target, backup)
                    if backup.read_bytes() != original or target.read_bytes() != original or target.is_symlink():
                        break
                    _atomic_write_text(target, updated, prefix=".hook-save-", copy_mode_from=target)
                    invalidate_manage_inventory_cache()
                    return 200, {"ok": True, "backupPath": str(backup)}
            except (ValueError, OSError, RecursionError):
                return 400, {"ok": False, "error": "hook_save_failed"}
        return 409, {"ok": False, "error": "hook_changed"}

    def _global_rules(self):
        return (self.gemini_dir / "GEMINI.md", self.home_dir / ".codex/AGENTS.md",
                self.home_dir / ".codex/AGENTS.override.md", self.home_dir / ".claude/CLAUDE.md")

    def _is_allowed_rule_path(self, raw_path: str, workspaces: Sequence[WorkspaceNode]) -> Optional[pathlib.Path]:
        if not raw_path or "\x00" in raw_path or not raw_path.startswith("/") or ".." in (req_p := pathlib.Path(raw_path)).parts:
            return None
        real_str = os.path.realpath(raw_path)
        if req_p in self._global_rules() and direct_config_path(req_p, self.home_dir):
            return req_p
        for ws in workspaces:
            wp = pathlib.Path(ws["fullPath"])
            for fn in ("AGENTS.md", "AGENTS.override.md", "GEMINI.md", "CLAUDE.md", ".claude/CLAUDE.md"):
                cand = wp / fn
                if raw_path == str(cand) and direct_config_path(cand, wp):
                    return cand
            rr = os.path.realpath(str(wp / ".agents" / "rules"))
            if direct_config_path(req_p, wp) and req_p.suffix.lower() == ".md" and not req_p.name.startswith(".") and os.path.dirname(real_str) == rr and _is_within(rr, os.path.realpath(str(wp))):
                return pathlib.Path(real_str)
        return None

    def save_rule_file(self, raw_path: str, content: str, workspaces: Sequence[WorkspaceNode], *, revision: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(content, str):
            return 400, {"ok": False, "error": "Rule content must be text."}
        if len(content.encode("utf-8")) > MAX_RULE_CONTENT_BYTES:
            return 400, {"ok": False, "error": "Rule file exceeds 512 KB safety limit."}
        if (target := self._is_allowed_rule_path(raw_path, workspaces)) is None:
            return 403, {"ok": False, "error": "Only recognized rule files can be edited."}
        try:
            with _CONFIG_WRITE_LOCK:
                backup_str = ""
                original = target.read_bytes() if target.is_file() else None
                if revision is not None and (original is None or hashlib.sha256(original).hexdigest() != revision):
                    return 409, {"ok": False, "error": "rule_changed"}
                mode = 0o644
                if original is not None:
                    mode = (target.stat().st_mode & 0o777) | 0o200
                    bfile = self._new_backup_dir(f"rule-{target.name}") / target.name
                    shutil.copy2(target, bfile)
                    backup_str = str(bfile)
                    if bfile.read_bytes() != original or target.read_bytes() != original or target.is_symlink():
                        return 409, {"ok": False, "error": "rule_changed"}
                _atomic_write_text(target, content, prefix=".rule-save-", mode=mode)
                invalidate_manage_inventory_cache()
                return 200, {"ok": True, "path": str(target), "lines": _line_count_text(content), "backupPath": backup_str}
        except OSError as exc:
            return 500, {"ok": False, "error": f"Save failed: {exc}"}

    def _iter_workspace_subdirs(
        self,
        ws_path: pathlib.Path,
        max_depth: Optional[int] = None,
        *,
        settings: Optional[LensSettings] = None,
        req_cache: Optional[Dict[Any, Any]] = None,
        watched_out: Optional[List[Tuple[str, int, int]]] = None,
    ) -> List[Tuple[pathlib.Path, str]]:
        cfg = settings if settings is not None else self._get_settings()
        eff_max = cfg.subdir_max_depth if max_depth is None else max_depth
        return iter_workspace_skill_subdirs(
            ws_path,
            max_depth=eff_max,
            skip_names=cfg.get_subdir_skip_names(),
            req_cache=req_cache,
            watched_out=watched_out,
        )

    def _check_single_skill_update(self, canon_dir: pathlib.Path, slug: str, workspaces: Sequence[WorkspaceNode]) -> Dict[str, Any]:
        canon_real, store_real = os.path.realpath(str(canon_dir)), os.path.realpath(str(self.store_dir))
        sk_md = canon_dir / "SKILL.md"
        local_lines = line_count(sk_md) if sk_md.is_file() else 0
        sc = self._read_sidecar_dict(canon_dir)
        src_url, src_kind, local_sha = str(sc.get("source") or "").strip(), str(sc.get("kind") or "").strip().lower(), str(sc.get("remoteCommitSha") or "").strip()
        base = {
            "slug": slug, "canonicalPath": canon_real, "status": "unsupported",
            "message": "Unmanaged source; maintain manually or bind a remote URL",
            "localLines": local_lines, "remoteLines": None, "localCommitSha": local_sha,
            "remoteCommitSha": "", "remoteCommitDate": "", "remoteCommitMessage": "",
            "checkedAt": dt.datetime.now().astimezone().strftime("%H:%M:%S"),
        }
        if not (_is_within(canon_real, store_real) and canon_real != store_real and src_url):
            return base
        if src_kind == "github" or src_url.startswith(("https://github.com/", "http://github.com/")):
            try:
                owner, repo, ref, subpath = str(sc.get("owner") or "").strip(), str(sc.get("repo") or "").strip(), str(sc.get("ref") or "").strip(), str(sc.get("subpath") or "").strip()
                if "/" in repo and not owner:
                    owner, repo = repo.split("/", 1)
                if not owner or not repo:
                    sp = parse_skill_source(src_url, home_dir=self.home_dir)
                    owner, repo, ref, subpath = sp.get("owner", ""), sp.get("repo", ""), ref or sp.get("ref", ""), subpath or sp.get("subpath", "")
                ci = self.fetch_github_latest_commit(owner, repo, ref, subpath)
                rsha, rmeta = ci.get("remoteCommitSha", ""), {"remoteCommitSha": ci.get("remoteCommitSha", ""), "remoteCommitDate": ci.get("remoteCommitDate", ""), "remoteCommitMessage": ci.get("remoteCommitMessage", "")}
                if local_sha and rsha and local_sha == rsha:
                    return {**base, **rmeta, "status": "up_to_date", "message": "Already up to date", "remoteLines": local_lines}
                _, remote_txt = self._fetch_github_tree(owner, repo, ref, subpath)
                if remote_txt is None:
                    return {**base, **rmeta, "status": "error", "message": "SKILL.md not found in remote directory"}
                rlines = _line_count_text(remote_txt)
                local_txt = sk_md.read_text(encoding="utf-8", errors="replace") if sk_md.is_file() else ""
                if (local_sha and rsha and local_sha != rsha) or remote_txt != local_txt:
                    return {**base, **rmeta, "status": "update_available", "message": f"Update available ({local_lines} lines → {rlines} lines)" if rlines != local_lines else "New remote commit available", "remoteLines": rlines}
                return {**base, **rmeta, "status": "up_to_date", "message": "Already up to date", "remoteLines": rlines}
            except (ValueError, FileNotFoundError, PermissionError, RuntimeError, OSError, json.JSONDecodeError) as exc:
                return {**base, "status": "error", "message": f"Update check failed: {exc}"}
        if src_kind == "local":
            if src_url.lower().endswith((".zip", ".md", ".markdown")):
                return {**base, "status": "unsupported", "message": "Automatic update check is not supported for local archives or single-file imports"}
            lsrc = expand_home_path(src_url, self.home_dir)
            if (lentry := _find_skill_entry_in_dir(lsrc) if lsrc.is_dir() else None) is None:
                return {**base, "status": "error", "message": f"Local source directory no longer exists: {display_path(lsrc, self.home_dir)}"}
            rlines = line_count(lentry)
            if compute_dir_sha256(lsrc) != compute_dir_sha256(canon_dir):
                return {**base, "status": "update_available", "message": f"Local source update available ({local_lines} lines → {rlines} lines)" if rlines != local_lines else "Local source files changed", "remoteLines": rlines}
            return {**base, "status": "up_to_date", "message": "Already up to date", "remoteLines": rlines}
        return base

    def check_skill_updates(self, workspaces: Sequence[WorkspaceNode], canonical_path: str = "", slug: str = "", check_all: bool = False) -> Dict[str, Any]:
        targets, seen = [], set()
        if check_all:
            try:
                if self.store_dir.is_dir():
                    for e in sorted(self.store_dir.iterdir(), key=lambda x: x.name):
                        if not e.name.startswith(".") and e.is_dir() and (e / "SKILL.md").is_file() and (r := os.path.realpath(str(e))) not in seen:
                            seen.add(r)
                            targets.append((pathlib.Path(r), safe_slug(e.name)))
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        elif canonical_path:
            if not os.path.isdir(r := os.path.realpath(canonical_path)):
                return {"ok": False, "error": f"Skill directory not found: {canonical_path}"}
            targets.append((pathlib.Path(r), safe_slug(slug or pathlib.Path(r).name)))
        elif slug:
            if not (cand := self.store_dir / (es := safe_slug(slug))).is_dir():
                return {"ok": False, "error": f"Not found in skill store: {es}"}
            targets.append((pathlib.Path(os.path.realpath(str(cand))), es))
        else:
            return {"ok": False, "error": "Specify canonicalPath, slug, or checkAll=true."}
        return {"ok": True, "results": [self._check_single_skill_update(cd, s, workspaces) for cd, s in targets]}

    def update_installed_skill(self, canonical_path: str, slug: str, workspaces: Sequence[WorkspaceNode], source_url: str = "") -> Dict[str, Any]:
        try:
            if not canonical_path or "\x00" in canonical_path:
                return {"ok": False, "error": "Invalid skill directory path."}
            canon_dir, store_real = pathlib.Path(os.path.realpath(canonical_path)), os.path.realpath(str(self.store_dir))
            if not _is_within(str(canon_dir), store_real) or str(canon_dir) == store_real:
                return {"ok": False, "error": "In-place upgrade is only allowed for store-managed skills, never external source repos."}
            if not canon_dir.is_dir():
                return {"ok": False, "error": f"Skill directory not found: {canonical_path}"}
            eff_slug, old_sc = safe_slug(slug or canon_dir.name), self._read_sidecar_dict(canon_dir)
            eff_src = (source_url or "").strip() or str(old_sc.get("source") or "").strip()
            if not eff_src:
                return {"ok": False, "error": "Skill has no update source; provide a GitHub URL or local directory path."}
            old_lines = line_count(canon_dir / "SKILL.md") if (canon_dir / "SKILL.md").is_file() else 0
            spec = parse_skill_source(eff_src, home_dir=self.home_dir)
            if spec["kind"] == "github":
                files, sk_txt = self._fetch_github_tree(spec["owner"], spec["repo"], spec["ref"], spec["subpath"])
                if sk_txt is None:
                    return {"ok": False, "error": "SKILL.md not found in remote GitHub directory."}
                cinfo = self.fetch_github_latest_commit(spec["owner"], spec["repo"], spec.get("ref", ""), spec.get("subpath", ""))
            else:
                files, sk_txt = self._list_local_skill_dir(spec["localPath"])
                cinfo = {}

            sp_parent = tempfile.mkdtemp(prefix=f".update-{eff_slug}-", dir=str(self.store_dir))
            sdir, backup_str = pathlib.Path(sp_parent) / eff_slug, ""
            sdir.mkdir(parents=True, exist_ok=True)
            try:
                self._write_staged_files(sdir, files, sk_txt)
                if not (sdir / "SKILL.md").is_file():
                    raise RuntimeError("Validation failed: upgrade package is missing SKILL.md")
                now_iso, new_lines = _utc_now(), line_count(sdir / "SKILL.md")
                sc = {
                    "source": spec["normalizedSource"], "kind": spec["kind"],
                    "owner": spec.get("owner", "") if spec["kind"] == "github" else "",
                    "repo": spec.get("repo", "") if spec["kind"] == "github" else "",
                    "ref": spec.get("ref", ""), "subpath": spec.get("subpath", ""),
                    "installedAt": old_sc.get("installedAt") or now_iso, "updatedAt": now_iso,
                    "contentSha256": compute_dir_sha256(sdir),
                    "remoteCommitSha": cinfo.get("remoteCommitSha", ""), "remoteCommitDate": cinfo.get("remoteCommitDate", ""), "remoteCommitMessage": cinfo.get("remoteCommitMessage", ""),
                }
                (sdir / ".agent-lens-source.json").write_text(json.dumps(sc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                bdir = self._new_backup_dir(f"update-{eff_slug}")
                bak_t = bdir / f"update-{eff_slug}"
                shutil.move(str(canon_dir), str(bak_t))
                try:
                    shutil.move(str(sdir), str(canon_dir))
                except Exception:
                    if not canon_dir.exists() and bak_t.exists():
                        shutil.move(str(bak_t), str(canon_dir))
                    raise
                backup_str = str(bdir)
            finally:
                shutil.rmtree(sp_parent, ignore_errors=True)

            cp_bak = pathlib.Path(backup_str) / "workspace-copies" if backup_str else None
            synced = [str(cp) for cp in self._find_all_managed_copies_for(os.path.realpath(str(canon_dir)), workspaces) if self._sync_managed_copy(canon_dir, cp, eff_slug, overwrite=True, backup_root_dir=cp_bak)[0]]
            invalidate_manage_inventory_cache()
            return {"ok": True, "slug": eff_slug, "storePath": str(canon_dir), "oldLines": old_lines, "newLines": new_lines, "remoteCommitSha": cinfo.get("remoteCommitSha", ""), "remoteCommitDate": cinfo.get("remoteCommitDate", ""), "backupDir": backup_str, "syncedCopies": synced}
        except (ValueError, FileNotFoundError, PermissionError, RuntimeError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def _read_sidecar_dict(self, canonical_dir: pathlib.Path) -> Dict[str, Any]:
        return safe_load_json(canonical_dir / ".agent-lens-source.json") or {}

    @staticmethod
    def _is_host_bundled_skill(rec: Dict[str, Any]) -> bool:
        if bool(rec.get("storeManaged")):
            return False
        if bool(rec.get("pluginName")) or str(rec.get("origin") or "") == "official":
            return True
        cp_low = str(rec.get("canonicalPath") or "").replace("\\", "/").lower()
        return any(seg in cp_low for seg in ("/plugins/", "/extensions/", "/marketplace/", "/builtin/"))

    def attach_usage_telemetry(
        self,
        inv: Dict[str, Any],
        usage_telemetry: Optional[Dict[str, Any]],
        *,
        _no_copy: bool = False,
        default_repo_path: Optional[pathlib.Path] = None,
    ) -> Dict[str, Any]:
        return self._attach_usage_telemetry(
            inv,
            usage_telemetry,
            _no_copy,
            default_repo_path=default_repo_path,
        )

    @staticmethod
    def _build_attach_meta(inv: Dict[str, Any]) -> Dict[str, Any]:
        ws_keys: List[Tuple[str, str]] = []
        for w in inv.get("workspaces") or ():
            fp = str(w.get("fullPath") or "").strip()
            if fp:
                try:
                    w_key = os.path.realpath(fp).rstrip("/").casefold()
                except OSError:
                    w_key = fp.rstrip("/").casefold()
            else:
                w_key = ""
            ws_keys.append((str(w.get("id") or ""), w_key))
        sk_keys: List[Tuple[str, str]] = []
        for sk in inv.get("skills") or ():
            raw_s = str(sk.get("slug") or "")
            sk_keys.append((raw_s.lower(), slugify_id(raw_s)))
        mcp_keys: List[Tuple[str, str, str, str, str]] = []
        for m in inv.get("mcpServers") or ():
            srv_name = str(m.get("name") or m.get("title") or "").replace("MCP · ", "").strip().lower()
            p_owner = str(m.get("pluginName") or "").strip().lower()
            mcp_keys.append((
                srv_name,
                slugify_id(srv_name),
                srv_name.replace("-", "_"),
                p_owner,
                slugify_id(p_owner) if p_owner else "",
            ))
        return {"ws": tuple(ws_keys), "skills": tuple(sk_keys), "mcp": tuple(mcp_keys)}

    @classmethod
    def _register_attach_meta(cls, inv: Dict[str, Any]) -> Dict[str, Any]:
        meta = cls._build_attach_meta(inv)
        with _MANAGE_INVENTORY_CACHE_LOCK:
            if len(_ATTACH_META_CACHE) >= _MAX_MANAGE_INVENTORY_CACHE_ENTRIES:
                _ATTACH_META_CACHE.clear()
            _ATTACH_META_CACHE[id(inv)] = (inv, meta)
        return meta

    def _attach_usage_telemetry(
        self,
        inv: Dict[str, Any],
        usage_telemetry: Optional[Dict[str, Any]],
        _no_copy: bool,
        default_repo_path: Optional[pathlib.Path] = None,
    ) -> Dict[str, Any]:
        if usage_telemetry is None and default_repo_path is None:
            return inv if _no_copy else copy.deepcopy(inv)
        with _MANAGE_INVENTORY_CACHE_LOCK:
            cached_meta_entry = _ATTACH_META_CACHE.get(id(inv))
        meta = cached_meta_entry[1] if (cached_meta_entry is not None and cached_meta_entry[0] is inv) else None

        out = dict(inv) if _no_copy else copy.deepcopy(inv)
        target_repo_key = ""
        if default_repo_path is not None:
            try:
                target_repo_key = os.path.realpath(str(pathlib.Path(default_repo_path).expanduser())).rstrip("/").casefold()
            except OSError:
                target_repo_key = str(default_repo_path).rstrip("/").casefold()

        ws_tel = (usage_telemetry.get("workspaces") if isinstance(usage_telemetry, dict) and isinstance(usage_telemetry.get("workspaces"), dict) else None)
        default_ws_id = ""
        ws_list = out.get("workspaces") or ()
        ws_meta = meta["ws"] if (meta is not None and len(meta["ws"]) == len(ws_list)) else None
        ws_out = []
        if ws_meta is not None:
            for w, (w_id, w_key) in zip(ws_list, ws_meta):
                w_row = dict(w)
                if target_repo_key and w_key == target_repo_key:
                    w_row["isCurrentRepo"] = True
                    if not default_ws_id:
                        default_ws_id = w_id
                if ws_tel is not None:
                    wt = ws_tel.get(w_id)
                    if isinstance(wt, dict):
                        w_row["sessionCount"] = int(wt.get("sessionCount") or 0)
                        w_row["runningSessionCount"] = int(wt.get("runningSessionCount") or 0)
                        w_row["lastActiveIso"] = str(wt.get("lastActiveIso") or "")
                    else:
                        w_row["sessionCount"] = 0
                        w_row["runningSessionCount"] = 0
                        w_row["lastActiveIso"] = ""
                ws_out.append(w_row)
        else:
            for w in ws_list:
                w_row = dict(w)
                if target_repo_key and (fp := str(w_row.get("fullPath") or "").strip()):
                    try:
                        w_key = os.path.realpath(fp).rstrip("/").casefold()
                    except OSError:
                        w_key = fp.rstrip("/").casefold()
                    if w_key == target_repo_key:
                        w_row["isCurrentRepo"] = True
                        default_ws_id = default_ws_id or str(w_row.get("id") or "")
                if ws_tel is not None:
                    wt = ws_tel.get(str(w_row.get("id") or ""))
                    wt_d = wt if isinstance(wt, dict) else {}
                    w_row["sessionCount"] = int(wt_d.get("sessionCount") or 0)
                    w_row["runningSessionCount"] = int(wt_d.get("runningSessionCount") or 0)
                    w_row["lastActiveIso"] = str(wt_d.get("lastActiveIso") or "")
                ws_out.append(w_row)
        out["workspaces"] = ws_out
        if default_ws_id:
            out["defaultWorkspaceId"] = default_ws_id

        if usage_telemetry is None:
            return out

        sk_tel = usage_telemetry.get("skills") if isinstance(usage_telemetry.get("skills"), dict) else {}
        mcp_tel = usage_telemetry.get("mcp") if isinstance(usage_telemetry.get("mcp"), dict) else {}
        sk_list = out.get("skills") or ()
        sk_meta = meta["skills"] if (meta is not None and len(meta["skills"]) == len(sk_list)) else None
        if sk_meta is not None:
            if _no_copy:
                out["skills"] = [
                    {**sk, "usage": sk_tel.get(k1) or sk_tel.get(k2) or _EMPTY_USAGE_RO}
                    for sk, (k1, k2) in zip(sk_list, sk_meta)
                ]
            else:
                out["skills"] = [
                    {**sk, "usage": sk_tel.get(k1) or sk_tel.get(k2) or {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}}}
                    for sk, (k1, k2) in zip(sk_list, sk_meta)
                ]
        else:
            out["skills"] = [
                {
                    **sk,
                    "usage": sk_tel.get(str(sk.get("slug") or "").lower())
                    or sk_tel.get(slugify_id(str(sk.get("slug") or "")))
                    or (_EMPTY_USAGE_RO if _no_copy else {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}}),
                }
                for sk in sk_list
            ]

        mcp_list = out.get("mcpServers") or ()
        mcp_meta = meta["mcp"] if (meta is not None and len(meta["mcp"]) == len(mcp_list)) else None
        mcp_out = []
        if mcp_meta is not None:
            for m, (k1, k2, k3, p1, p2) in zip(mcp_list, mcp_meta):
                u_m = (
                    mcp_tel.get(k1)
                    or mcp_tel.get(k2)
                    or mcp_tel.get(k3)
                    or (mcp_tel.get(p1) if p1 else None)
                    or (mcp_tel.get(p2) if p2 else None)
                    or (_EMPTY_USAGE_RO if _no_copy else {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}})
                )
                mcp_out.append({**m, "usage": u_m})
        else:
            for m in mcp_list:
                srv_name = str(m.get("name") or m.get("title") or "").replace("MCP · ", "").strip().lower()
                p_owner = str(m.get("pluginName") or "").strip().lower()
                u_m = (
                    mcp_tel.get(srv_name)
                    or mcp_tel.get(slugify_id(srv_name))
                    or mcp_tel.get(srv_name.replace("-", "_"))
                    or (mcp_tel.get(p_owner) if p_owner else None)
                    or (mcp_tel.get(slugify_id(p_owner)) if p_owner else None)
                    or (_EMPTY_USAGE_RO if _no_copy else {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}})
                )
                mcp_out.append({**m, "usage": u_m})
        out["mcpServers"] = mcp_out
        out["usageTelemetry"] = {
            "totalSessions": int(usage_telemetry.get("totalSessions") or 0),
            "runningSessions": int(usage_telemetry.get("runningSessions") or 0),
        }
        return out

    def get_manage_inventory(
        self,
        workspaces: Sequence[WorkspaceNode],
        global_baseline: Dict[str, Any],
        audit_findings: Sequence[AuditFinding],
        _no_copy: bool = False,
        usage_telemetry: Optional[Dict[str, Any]] = None,
        default_repo_path: Optional[pathlib.Path] = None,
    ) -> Dict[str, Any]:
        gb_items = global_baseline.get("items") if isinstance(global_baseline, dict) else ()
        gb_tb = global_baseline.get("tokenBudget") if isinstance(global_baseline, dict) else None
        gb_tb_key = tuple(gb_tb.items()) if isinstance(gb_tb, dict) else gb_tb
        gb_sig_tuple = tuple([
            (
                it.get("id") or "",
                it.get("kind") or "",
                it.get("fullPath") or "",
                it.get("pluginName") or "",
                it.get("title") or "",
                it.get("scope") or "",
                it.get("excerpt") or "",
                it.get("subtitle") or "",
                it.get("origin") or "",
                it.get("originLabel") or "",
                it.get("tokens") or 0,
            )
            for it in (gb_items or ())
            if isinstance(it, dict)
        ])
        inv_key = (
            str(self.home_dir), str(self.code_root), str(self.global_agents_dir), str(self.gemini_dir), str(self.store_dir), str(self.backup_root),
            tuple([
                (
                    ws.get("id") or "",
                    ws.get("label") or "",
                    ws.get("relPath") or "",
                    ws.get("fullPath") or "",
                    int(ws.get("mountedCount") or 0),
                    ws.get("projectName") or "",
                    tuple(ws.get("projectFolders") or ()),
                    tuple(ws["tokenBudget"].items()) if isinstance(ws.get("tokenBudget"), dict) else ws.get("tokenBudget"),
                )
                for ws in workspaces
            ]),
            gb_sig_tuple,
            gb_tb_key,
            tuple([(f.get("id") or "", f.get("path") or "", f.get("category") or "", f.get("title") or "", f.get("detail") or "") for f in audit_findings]),
            os.environ.get("PATH", ""), id(detect_agent_capabilities),
            _git_env_sig(),
        )
        with _MANAGE_INVENTORY_CACHE_LOCK:
            hit = _MANAGE_INVENTORY_CACHE.get(inv_key)
        if hit is not None and _inv_paths_still_match(hit[0], home_dir=self.home_dir):
            return self._attach_usage_telemetry(hit[1], usage_telemetry, _no_copy, default_repo_path=default_repo_path)

        allow_pc = (
            detect_agent_capabilities is _ORIG_DETECT_AGENT_CAPS
            and getattr(self._run_git_safe, "__func__", None) is _ORIG_RUN_GIT_SAFE
        )
        pc_key = ""
        if allow_pc:
            from . import parse_cache as _pc

            pc_key_obj = (
                str(self.home_dir), str(self.code_root), str(self.global_agents_dir), str(self.gemini_dir), str(self.store_dir), str(self.backup_root),
                [(str(ws.get("id") or ""), str(ws.get("label") or ""), str(ws.get("relPath") or ""), str(ws.get("fullPath") or ""), int(ws.get("mountedCount") or 0), ws.get("projectName"), ws.get("projectFolders") or [], ws.get("tokenBudget")) for ws in workspaces],
                gb_sig_tuple,
                gb_tb,
                [(str(f.get("id") or ""), str(f.get("path") or ""), str(f.get("category") or ""), str(f.get("title") or ""), str(f.get("detail") or "")) for f in audit_findings],
                os.environ.get("PATH", ""),
                _git_env_sig(),
            )
            pc_key = hashlib.sha256(json.dumps(pc_key_obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()[:32]
            pc_hit = _pc.cache_get(self.home_dir, "manage_inv_v1", "3", pc_key, "v3")
            if isinstance(pc_hit, dict) and isinstance(pc_hit.get("payload"), dict):
                w_sig = _deserialize_inv_watched(pc_hit.get("watched"))
                if w_sig is not None and _inv_paths_still_match(w_sig, home_dir=self.home_dir):
                    inv_pc = pc_hit["payload"]
                    with _MANAGE_INVENTORY_CACHE_LOCK:
                        if len(_MANAGE_INVENTORY_CACHE) >= _MAX_MANAGE_INVENTORY_CACHE_ENTRIES:
                            _MANAGE_INVENTORY_CACHE.clear()
                        _MANAGE_INVENTORY_CACHE[inv_key] = (w_sig, inv_pc)
                    self._register_attach_meta(inv_pc)
                    return self._attach_usage_telemetry(inv_pc, usage_telemetry, _no_copy, default_repo_path=default_repo_path)

        cfg = self._get_settings()
        ws_paths_list = [pathlib.Path(ws["fullPath"]) for ws in workspaces]
        subdir_req_cache: Dict[Any, Any] = {}
        watched_subdir_stats: List[Tuple[str, int, int, int]] = []
        watched_extra_skill_dirs: List[str] = []
        store_real = os.path.realpath(str(self.store_dir))
        official_idx = load_official_plugins_index(self.gemini_dir)
        skills_by_real: Dict[str, Dict[str, Any]] = {}
        canon_sha_cache: Dict[str, str] = {}
        val_canon_cache: Dict[str, Optional[pathlib.Path]] = {}

        def _ensure_skill(cdir: pathlib.Path, fb_slug: str, _depth: int = 0) -> Optional[Dict[str, Any]]:
            try:
                rdir = pathlib.Path(os.path.realpath(str(cdir)))
                sk_md = rdir / "SKILL.md"
                if not os.path.isfile(str(sk_md)):
                    return None
            except OSError:
                return None
            if _depth < 3 and (mm := self._read_managed_marker(rdir)):
                if (m_cp := str(mm.get("canonicalPath") or "").strip()) and os.path.realpath(m_cp) != str(rdir) and pathlib.Path(m_cp).is_dir():
                    return _ensure_skill(pathlib.Path(m_cp), str(mm.get("slug") or fb_slug or rdir.name), _depth + 1)
            if (rk := str(rdir)) in skills_by_real:
                return skills_by_real[rk]
            txt = read_text_stat_cached(sk_md)
            if txt is None:
                return None
            slug = safe_slug(fb_slug or rdir.name)
            _, name, desc = _parse_skill_metadata(txt, slug)
            in_store = _is_within(rk, store_real) and rk != store_real
            sc = self._read_sidecar_dict(rdir)
            surl = str(sc.get("source") or "")
            skind = rk_raw if (rk_raw := str(sc.get("kind") or "").strip().lower()) in ("github", "local", "url", "upload") else "manual"
            csha = str(sc.get("contentSha256") or "") or (compute_dir_sha256(rdir) if in_store else "")
            orig, olbl = resolve_skill_origin(rdir, self.gemini_dir, official_idx)
            body_tok = max(1, len(txt) // 4)
            pre_tok = max(10, len(f"- **{slug}**: {desc}") // 4 + 6)
            rec = {
                "slug": slug, "name": name, "description": desc, "origin": orig, "originLabel": olbl,
                "storeManaged": in_store, "canonicalPath": rk, "sourceUrl": surl, "sourceKind": skind,
                "installedAt": str(sc.get("installedAt") or ""), "updatedAt": str(sc.get("updatedAt") or sc.get("installedAt") or ""),
                "remoteCommitSha": str(sc.get("remoteCommitSha") or ""), "remoteCommitDate": str(sc.get("remoteCommitDate") or ""),
                "contentSha256": csha, "canCheckUpdate": bool(in_store and surl and (skind == "github" or (skind == "local" and not surl.lower().endswith((".zip", ".md", ".markdown"))))),
                "lines": _line_count_text(txt), "tokens": body_tok, "preloadTokens": pre_tok, "bodyTokens": body_tok,
                "excerpt": _excerpt_from_text(txt, 160, 12000),
                "fileUrl": to_file_url(sk_md), "mounts": [], "_mountKeys": set(),
            }
            skills_by_real[rk] = rec
            return rec

        def _add_mount(rec: Dict[str, Any], scope: str, agent: str, lp: pathlib.Path, ws_id: str = "", ws_lbl: str = "", rel_dir: str = "", shared: bool = False, via_m: bool = False, via_c: bool = False, drifted: bool = False, dkind: str = "") -> None:
            mk = (scope, ws_id, rel_dir, agent, str(lp), via_m, via_c)
            if mk not in rec["_mountKeys"]:
                rec["_mountKeys"].add(mk)
                rec["mounts"].append({"scope": scope, "workspaceId": ws_id, "workspaceLabel": ws_lbl, "relDir": rel_dir, "agent": agent, "linkPath": str(lp), "sharedViaBridge": shared, "viaManifest": via_m, "viaCopy": via_c, "copyDrifted": drifted, "copyDriftKind": dkind})

        def _inspect_drift(cp_str: str, copy_dir: pathlib.Path, marker: Dict[str, Any]) -> Tuple[bool, str]:
            if cp_str not in val_canon_cache:
                try:
                    val_canon_cache[cp_str] = self._validate_canonical_skill_dir(cp_str, workspaces=workspaces)
                except (ValueError, FileNotFoundError, PermissionError, OSError):
                    val_canon_cache[cp_str] = None
            if (val := val_canon_cache[cp_str]) is None:
                return False, ""
            cr = os.path.realpath(str(val))
            csha = canon_sha_cache.get(cr)
            if csha is None:
                csha = compute_dir_sha256(pathlib.Path(cr))
                if csha:
                    canon_sha_cache[cr] = csha
            if not csha or (copy_sha := compute_dir_sha256(copy_dir)) == csha:
                return False, ""
            return (True, "local_modified") if (msha := str(marker.get("contentSha256") or "")) and copy_sha != msha else (True, "store_updated")

        try:
            if self.store_dir.is_dir():
                with os.scandir(str(self.store_dir)) as it:
                    store_entries = sorted(it, key=lambda x: x.name)
                for se in store_entries:
                    if not se.name.startswith("."):
                        try:
                            if se.is_dir(follow_symlinks=True):
                                _ensure_skill(pathlib.Path(se.path), se.name)
                        except OSError:
                            continue
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

        gm = self.gemini_dir / "config" / "skills.json"
        gm_real: Set[str] = set()
        for ms, md, mp in iter_skills_from_manifest(gm, gm.parent, self.home_dir, skip_symlinks=True):
            marker = self._read_managed_marker(md)
            if marker and (m_cp := str(marker.get("canonicalPath") or "").strip()) and pathlib.Path(m_cp).is_dir():
                if (rec := _ensure_skill(pathlib.Path(m_cp), str(marker.get("slug") or ms))) is not None and rec["canonicalPath"] not in gm_real:
                    df, dk = _inspect_drift(m_cp, md, marker)
                    _add_mount(rec, "global", "antigravity", md, via_c=True, drifted=df, dkind=dk)
            elif (rec := _ensure_skill(md, ms)) is not None:
                gm_real.add(rec["canonicalPath"])
                _add_mount(rec, "global", "antigravity", mp, via_m=True)
        g_a, g_c = self.global_agents_dir / "skills", self.home_dir / ".claude" / "skills"
        for sk_dir, agent, bridged in ((g_a, "antigravity", False), (self.home_dir / ".codex" / "skills", "codex", False), (g_c, "claude", _is_bridged_dir(g_c, g_a))):
            try:
                if sk_dir.is_dir():
                    with os.scandir(str(sk_dir)) as it:
                        sk_entries = sorted(it, key=lambda x: x.name)
                    for ent in sk_entries:
                        if ent.name.startswith("."):
                            continue
                        watched_extra_skill_dirs.append(ent.path)
                        e = pathlib.Path(ent.path)
                        marker = self._read_managed_marker(e)
                        if marker and (m_cp := str(marker.get("canonicalPath") or "").strip()) and pathlib.Path(m_cp).is_dir():
                            if (rec := _ensure_skill(pathlib.Path(m_cp), str(marker.get("slug") or ent.name))) is not None:
                                if not (agent == "antigravity" and rec["canonicalPath"] in gm_real):
                                    prim = not bridged
                                    df, dk = _inspect_drift(m_cp, e, marker) if prim else (False, "")
                                    _add_mount(rec, "global", agent, e, shared=bridged, via_c=prim, drifted=df, dkind=dk)
                        elif (rec := _ensure_skill(e, ent.name)) is not None:
                            if not (agent == "antigravity" and rec["canonicalPath"] in gm_real):
                                _add_mount(rec, "global", agent, e, shared=bridged)
            except OSError:
                continue

        def _scan_scope(scope: str, base: pathlib.Path, ws_id: str, ws_lbl: str, rel_dir: str = "") -> None:
            base_str = str(base)
            has_ag_dir = os.path.isdir(os.path.join(base_str, ".agents"))
            has_cl_dir = os.path.isdir(os.path.join(base_str, ".claude"))
            if not has_ag_dir and not has_cl_dir:
                return
            mset: Set[str] = set()
            if has_ag_dir:
                mpath = base / ".agents" / "skills.json"
                if os.path.isfile(str(mpath)):
                    for ms, md, mp in iter_skills_from_manifest(mpath, mpath.parent, self.home_dir, skip_symlinks=True):
                        marker = self._read_managed_marker(md)
                        if marker and (m_cp := str(marker.get("canonicalPath") or "").strip()) and pathlib.Path(m_cp).is_dir():
                            if (rec := _ensure_skill(pathlib.Path(m_cp), str(marker.get("slug") or ms))) is not None and rec["canonicalPath"] not in mset:
                                df, dk = _inspect_drift(m_cp, md, marker)
                                _add_mount(rec, scope, "antigravity", md, ws_id, ws_lbl, rel_dir, via_c=True, drifted=df, dkind=dk)
                        elif (rec := _ensure_skill(md, ms)) is not None:
                            mset.add(rec["canonicalPath"])
                            _add_mount(rec, scope, "antigravity", mp, ws_id, ws_lbl, rel_dir, via_m=True)
            a_sk = base / ".agents" / "skills"
            c_sk = base / ".claude" / "skills"
            targets_sc: List[Tuple[pathlib.Path, str, bool]] = []
            if has_ag_dir:
                targets_sc.append((a_sk, "antigravity", False))
            if has_cl_dir:
                targets_sc.append((c_sk, "claude", _is_bridged_dir(c_sk, a_sk)))
            for sk_dir, agent, bridged in targets_sc:
                try:
                    sk_str = str(sk_dir)
                    if not os.path.isdir(sk_str):
                        continue
                    with os.scandir(sk_str) as it:
                        sk_entries = sorted(it, key=lambda x: x.name)
                    for ent in sk_entries:
                        if ent.name.startswith("."):
                            continue
                        watched_extra_skill_dirs.append(ent.path)
                        e = pathlib.Path(ent.path)
                        marker = self._read_managed_marker(e) if (agent == "antigravity" or bridged) else None
                        if marker and marker.get("canonicalPath") and pathlib.Path(str(marker["canonicalPath"])).is_dir():
                            if (rec := _ensure_skill(pathlib.Path(str(marker["canonicalPath"])), str(marker.get("slug") or ent.name))) is not None:
                                prim = agent == "antigravity" and not bridged
                                df, dk = _inspect_drift(str(marker["canonicalPath"]), e, marker) if prim else (False, "")
                                _add_mount(rec, scope, agent, e, ws_id, ws_lbl, rel_dir, shared=bridged, via_c=prim, drifted=df, dkind=dk)
                        elif (rec := _ensure_skill(e, ent.name)) is not None:
                            eff_a = "codex" if (agent == "antigravity" and rec["canonicalPath"] in mset) else agent
                            _add_mount(rec, scope, eff_a, e, ws_id, ws_lbl, rel_dir, shared=bridged)
                except OSError:
                    continue

        for ws in workspaces:
            wp = pathlib.Path(ws["fullPath"])
            _scan_scope("workspace", wp, ws["id"], ws["label"])
            for sp, rdir in self._iter_workspace_subdirs(wp, settings=cfg, req_cache=subdir_req_cache, watched_out=watched_subdir_stats):
                _scan_scope("subdir", sp, ws["id"], ws["label"], rdir)

        for it in gb_items or ():
            if isinstance(it, dict) and it.get("kind") == "skill" and (fp_raw := str(it.get("fullPath") or "").strip()):
                p_obj = pathlib.Path(fp_raw)
                sk_dir = p_obj.parent if p_obj.is_file() else p_obj
                try:
                    marker = self._read_managed_marker(sk_dir)
                    if marker and (m_cp := str(marker.get("canonicalPath") or "").strip()) and pathlib.Path(m_cp).is_dir():
                        cp_path = pathlib.Path(m_cp)
                        rec = skills_by_real.get(os.path.realpath(m_cp)) or _ensure_skill(cp_path, str(marker.get("slug") or it.get("label") or sk_dir.name))
                        if rec is not None:
                            if (pname := str(it.get("pluginName") or "").strip()) and not rec.get("pluginName"):
                                rec["pluginName"] = pname
                            if not any(m["scope"] == "global" and m["agent"] == "antigravity" for m in rec["mounts"]):
                                df, dk = _inspect_drift(m_cp, sk_dir, marker)
                                _add_mount(rec, "global", "antigravity", sk_dir, via_c=True, drifted=df, dkind=dk)
                    else:
                        rec = skills_by_real.get(os.path.realpath(str(sk_dir))) or _ensure_skill(sk_dir, str(it.get("label") or sk_dir.name))
                        if rec is not None:
                            if (pname := str(it.get("pluginName") or "").strip()) and not rec.get("pluginName"):
                                rec["pluginName"] = pname
                            if not any(m["scope"] == "global" and m["agent"] == "antigravity" for m in rec["mounts"]):
                                _add_mount(rec, "global", "antigravity", sk_dir)
                except OSError:
                    continue

        managed_skills, used_ids = [], set()
        for rec in sorted(
            skills_by_real.values(),
            key=lambda r: (1 if self._is_host_bundled_skill(r) else 0, 0 if r["mounts"] else 1, 0 if r["storeManaged"] else 1, r["slug"]),
        ):
            base_id = f"managed-skill-{slugify_id(rec['slug'])}"
            sid, idx = base_id, 2
            while sid in used_ids:
                sid, idx = f"{base_id}-{idx}", idx + 1
            used_ids.add(sid)
            rec.pop("_mountKeys", None)
            rec["hostBundled"] = self._is_host_bundled_skill(rec)
            rec["driftedCopyCount"] = sum(1 for m in rec["mounts"] if m.get("copyDrifted"))
            rec["localModifiedCopyCount"] = sum(1 for m in rec["mounts"] if m.get("copyDrifted") and m.get("copyDriftKind") == "local_modified")
            managed_skills.append({"id": sid, **rec})

        managed_rules, seen_rules = [], set()
        r_orig, r_lbl = resolve_rule_origin()

        def _add_rule(
            rpath: pathlib.Path,
            title: str,
            scope: str,
            slbl: str,
            ws_id: str,
            ws_lbl: str,
            rule_root: pathlib.Path,
        ) -> None:
            try:
                p_str = str(rpath)
                if not os.path.isfile(p_str) or (rr := os.path.realpath(p_str)) in seen_rules:
                    return
                seen_rules.add(rr)
                with open(p_str, "rb") as stream:
                    raw = stream.read(MAX_RULE_CONTENT_BYTES + 1)
                raw_txt = raw[:MAX_RULE_CONTENT_BYTES].decode("utf-8", errors="replace")
                ro = (
                    not os.access(p_str, os.W_OK)
                    or len(raw) > MAX_RULE_CONTENT_BYTES
                    or not direct_config_path(rpath, rule_root)
                )
            except OSError:
                return
            managed_rules.append({
                "id": f"rule-{slugify_id((ws_id or 'global') + '-' + rpath.parent.name + '-' + rpath.name)}", "title": title, "scope": scope, "scopeLabel": slbl,
                "revision": hashlib.sha256(raw).hexdigest(),
                "workspaceId": ws_id, "workspaceLabel": ws_lbl, "origin": r_orig, "originLabel": r_lbl, "path": p_str,
                "displayPath": display_path(rpath, self.home_dir), "lines": _line_count_text(raw_txt), "tokens": max(1, len(raw_txt) // 4),
                "readOnlyOnDisk": ro, "content": raw_txt, "fileUrl": to_file_url(rpath),
            })

        for path in self._global_rules():
            if os.path.isfile(str(path)):
                _add_rule(path, f"{path.name} Global Rules", "global", "Global Rule", "", "Global", self.home_dir)
        for ws in workspaces:
            wp_str = ws["fullPath"]
            wp = pathlib.Path(wp_str)
            for fn in ("AGENTS.md", "AGENTS.override.md", "GEMINI.md", "CLAUDE.md", ".claude/CLAUDE.md"):
                cand_s = os.path.join(wp_str, fn)
                if os.path.isfile(cand_s):
                    _add_rule(pathlib.Path(cand_s), f"{ws['label']} · {fn}", "workspace", "Workspace Rule", ws["id"], ws["label"], wp)
            try:
                rd_str = os.path.join(wp_str, ".agents", "rules")
                if os.path.isdir(rd_str):
                    with os.scandir(rd_str) as it:
                        r_entries = sorted(it, key=lambda x: x.name)
                    for re_ent in r_entries:
                        if not re_ent.name.startswith(".") and re_ent.name.lower().endswith(".md"):
                            _add_rule(pathlib.Path(re_ent.path), f"{ws['label']} · {re_ent.name}", "workspace", "Workspace Rule", ws["id"], ws["label"], wp)
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

        managed_hooks, seen_hooks = [], set()

        def _add_hooks(raw_hooks: Sequence[Dict[str, Any]], ws_id: str, ws_lbl: str) -> None:
            for idx, hk in enumerate(raw_hooks):
                name = str(hk.get("name") or f"hook-{idx + 1}").strip()
                slbl = str(hk.get("scopeLabel") or ("Workspace" if ws_id else "Global")).strip()
                scope = "workspace" if slbl.lower() == "workspace" else "global"
                fp_s = str(hk.get("filePath") or "").strip()
                if (scope == "global" and ws_id) or (dedup := (scope, tuple(hk["location"]), fp_s)) in seen_hooks:
                    continue
                seen_hooks.add(dedup)
                ev = str(hk.get("eventName") or "").strip() or (name.split(":", 1)[1].strip() if ":" in name else name)
                managed_hooks.append({
                    "id": f"hook:{scope}:{ws_id or 'global'}:{len(managed_hooks) + 1}", "name": name, "scope": scope, "scopeLabel": slbl,
                    "workspaceId": ws_id, "workspaceLabel": ws_lbl or "Global",
                    "agent": hk["agent"], "location": hk["location"],
                    "eventName": ev, "filePath": fp_s, "displayPath": display_home_path(pathlib.Path(fp_s), self.home_dir) if fp_s else "",
                    "commandSummary": str(hk.get("commandSummary") or ""), "command": str(hk.get("command") or hk.get("commandSummary") or ""),
                    "readOnly": hk["readOnly"], **({"matcher": str(hk["matcher"])} if hk.get("matcher") else {}),
                })

        _add_hooks(scan_configured_hooks(self.home_dir, self.gemini_dir, None), "", "Global")
        for ws in workspaces:
            _add_hooks(scan_configured_hooks(self.home_dir, self.gemini_dir, pathlib.Path(ws["fullPath"]), include_global=False), ws["id"], ws["label"])

        git_ignore_map, git_ignore_watched = self._inspect_workspaces_git_ignore_batch(ws_paths_list)
        codex_watched: List[str] = []
        codex_catalog = _codex_skill_catalog(self.home_dir, watched_out=codex_watched)

        inv_payload = {
            "storeDir": str(self.store_dir), "storeDisplayPath": display_home_path(self.store_dir, self.home_dir),
            "configInfo": cfg.to_config_info(home_dir=self.home_dir, store_dir=self.store_dir, backup_root=self.backup_root, code_root=self.code_root),
            "agentCapabilities": detect_agent_capabilities(self.home_dir),
            "skills": managed_skills, "rules": managed_rules, "hooks": managed_hooks,
            "codexCatalog": codex_catalog,
            "plugins": [dict(it) for it in (gb_items or ()) if isinstance(it, dict) and it.get("kind") == "plugin"],
            "mcpServers": [dict(it) for it in (gb_items or ()) if isinstance(it, dict) and it.get("kind") == "mcp"],
            "projects": discover_projects(self.gemini_dir),
            "tokenBudget": global_baseline.get("tokenBudget") if isinstance(global_baseline, dict) else None,
            "workspaces": [
                {
                    "id": ws["id"], "label": ws["label"], "relPath": ws["relPath"], "fullPath": ws["fullPath"],
                    "mountedCount": int(ws.get("mountedCount") or 0), "projectName": ws.get("projectName"),
                    "projectFolders": ws.get("projectFolders") or [], "tokenBudget": ws.get("tokenBudget"),
                    **git_ignore_map.get(ws["fullPath"], {"isGitRepo": False, "agentsIgnored": True, "gitExcludePath": ""}),
                }
                for ws in workspaces
            ],
            "auditFindings": list(audit_findings),
        }

        watched = [
            *(str(p) for p in self._global_rules()), *(str(p) for p, _ in hook_files(self.home_dir, self.gemini_dir)),
            *(str(it["fullPath"]) for it in (gb_items or ()) if isinstance(it, dict) and it.get("fullPath")),
            str(self.store_dir), str(self.gemini_dir), str(self.gemini_dir / "GEMINI.md"),
            str(self.gemini_dir / "config"), str(self.gemini_dir / "config" / "skills.json"),
            str(self.gemini_dir / "config" / "config.json"), str(self.gemini_dir / "config" / "mcp_config.json"),
            str(self.gemini_dir / "config" / "projects"),
            str(self.gemini_dir / "antigravity"), str(self.gemini_dir / "antigravity" / "mcp_config.json"),
            str(self.global_agents_dir), str(self.global_agents_dir / "skills"), str(self.global_agents_dir / "hooks.json"),
            str(self.home_dir / ".claude"), str(self.home_dir / ".claude" / "skills"), str(self.home_dir / ".claude" / "settings.json"),
            str(self.home_dir / ".codex"), str(self.home_dir / ".codex" / "skills"),
            str(self.home_dir / ".config"), str(self.home_dir / ".config" / "agent-lens"),
            str(self.home_dir / ".config" / "agent-lens" / "settings.json"),
            *codex_watched,
            *git_ignore_watched,
            *watched_extra_skill_dirs,
        ]
        try:
            if (pdir := self.gemini_dir / "config" / "projects").is_dir():
                watched.extend(str(pf) for pf in sorted(pdir.glob("*.json"), key=lambda x: x.name))
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        for ws in workspaces:
            wp = pathlib.Path(ws["fullPath"])
            watched.extend(str(wp / s) for s in (
                "AGENTS.md", "GEMINI.md", "CLAUDE.md", "AGENTS.override.md",
                ".claude", ".claude/CLAUDE.md", ".claude/skills", ".claude/settings.json", ".claude/settings.local.json",
                ".codex", ".codex/hooks.json",
                ".gemini", ".gemini/settings.json",
                ".agents", ".agents/rules", ".agents/skills", ".agents/skills.json", ".agents/hooks.json",
                ".gitignore",
            ))
            if (ep := _resolve_local_git_exclude_path(wp)) is not None:
                watched.append(str(ep))

        def _watch_dir(dstr: str) -> None:
            if not dstr:
                return
            watched.append(dstr)
            try:
                for dp, dns, fns in os.walk(dstr):
                    dns[:] = [d for d in dns if not d.startswith(".") and d not in _SUBDIR_SKIP_NAMES]
                    watched.append(dp)
                    watched.extend(os.path.join(dp, fn) for fn in fns if not fn.startswith(".") or fn in (".agent-lens-source.json", ".agent-lens-managed.json", ".agent-lens-managed-copy.json"))
            except OSError:
                watched.append(dstr)

        for sk in managed_skills:
            if (cp := str(sk.get("canonicalPath") or "")):
                if any(m.get("viaCopy") for m in (sk.get("mounts") or ())):
                    _watch_dir(cp)
                else:
                    watched.extend([cp, os.path.join(cp, "SKILL.md"), os.path.join(cp, ".agent-lens-source.json")])
            for m in sk.get("mounts") or ():
                if (lp := str(m.get("linkPath") or "")):
                    _watch_dir(lp) if m.get("viaCopy") else watched.append(lp)
        watched.extend(str(r["path"]) for r in managed_rules if r.get("path"))
        watched.extend(str(h["filePath"]) for h in managed_hooks if h.get("filePath"))
        # Merge already-stat'd subdir entries with remaining paths and prune redundant ENOENT children
        sub_sig_map = {t[0]: t for t in watched_subdir_stats}
        extra_w = [p for p in dict.fromkeys(watched) if p not in sub_sig_map]
        sig = prune_redundant_missing_watched(list(sub_sig_map.values()) + list(_inv_paths_sig(extra_w, home_dir=self.home_dir)))
        with _MANAGE_INVENTORY_CACHE_LOCK:
            if len(_MANAGE_INVENTORY_CACHE) >= _MAX_MANAGE_INVENTORY_CACHE_ENTRIES:
                _MANAGE_INVENTORY_CACHE.clear()
            _MANAGE_INVENTORY_CACHE[inv_key] = (sig, inv_payload)
        self._register_attach_meta(inv_payload)
        if allow_pc and pc_key:
            from . import parse_cache as _pc

            _pc.cache_put(self.home_dir, "manage_inv_v1", "3", pc_key, "v3", {"watched": [list(t) for t in sig], "payload": inv_payload})
        return self._attach_usage_telemetry(inv_payload, usage_telemetry, _no_copy, default_repo_path=default_repo_path)

    def _is_allowed_dangling_symlink(self, p: pathlib.Path, workspaces: Sequence[WorkspaceNode]) -> bool:
        if "\x00" in str(p) or not str(p).startswith("/") or ".." in p.parts:
            return False
        exact = {str(link) for link in self._get_settings().get_dotfile_links(home_dir=self.home_dir, gemini_dir=self.gemini_dir)} | {str(self.home_dir / ".claude" / "skills")}
        parents = {os.path.realpath(str(d)) for d in (self.global_agents_dir / "skills", self.home_dir / ".codex" / "skills", self.home_dir / ".claude" / "skills", self.gemini_dir / "config")}
        for ws in workspaces:
            wp = pathlib.Path(ws["fullPath"])
            exact.update([str(wp / "AGENTS.md"), str(wp / "GEMINI.md"), str(wp / ".claude" / "skills")])
            parents.update(os.path.realpath(str(wp / sub)) for sub in (".agents/skills", ".agents/rules", ".claude/skills"))
            for sp, _ in self._iter_workspace_subdirs(wp):
                exact.add(str(sp / ".claude" / "skills"))
                parents.update(os.path.realpath(str(sp / sub)) for sub in (".agents/skills", ".claude/skills"))
        return str(p) in exact or os.path.realpath(str(p.parent)) in parents

    def remove_stale_permissions_batch(self, *, raw_path: str = "", grant_entries: Optional[Sequence[str]] = None, confirm: bool = False) -> Tuple[int, Dict[str, Any]]:
        if confirm is not True:
            return 400, {"ok": False, "error": "confirmation_required", "message": "Explicit user confirmation is required before modifying config.json."}
        cfg_path = self.gemini_dir / "config" / "config.json"
        if (cleaned := (raw_path or "").strip()) and ("\x00" in cleaned or os.path.realpath(cleaned) != os.path.realpath(str(cfg_path))):
            return 403, {"ok": False, "error": "path_outside_allowlist", "message": "Only the global allowlist in ~/.gemini/config/config.json can be edited."}
        if not cfg_path.is_file():
            return 404, {"ok": False, "error": "config_not_found", "message": "config.json not found."}
        cands = list(dict.fromkeys(x for x in (grant_entries or ()) if isinstance(x, str) and x.strip()))
        if not cands:
            return 400, {"ok": False, "error": "missing_grant_entries", "message": "Provide at least one stale grant entry to remove."}
        try:
            from . import audit as audit_mod
            cfg_data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            allow = ((cfg_data.get("userSettings") or {}).get("globalPermissionGrants") or {}).get("allow") if isinstance(cfg_data, dict) else None
            if not isinstance(allow, list):
                return 400, {"ok": False, "error": "no_stale_grants_matched", "message": "No globalPermissionGrants.allow list found in config.json."}
            settings_obj = self._get_settings()
            stale_set = {c for c in cands if audit_mod._is_stale_permission_entry(c, self.home_dir, settings=settings_obj)}
            removed = [e for e in allow if isinstance(e, str) and e in stale_set]
            new_allow = [e for e in allow if not (isinstance(e, str) and e in stale_set)]
            if not removed:
                return 400, {"ok": False, "error": "no_stale_grants_matched", "message": "None of the requested grant entries matched a verified stale entry in config.json."}
            bdir = self._new_backup_dir("fix-permissions-batch")
            bfile = bdir / "config.json"
            shutil.copy2(str(cfg_path), str(bfile))
            (bdir / "removed-grants.json").write_text(json.dumps({"action": "remove_stale_permissions_batch", "path": str(cfg_path), "removedCount": len(removed), "removedEntries": removed, "removedAt": _utc_now()}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            cfg_data["userSettings"]["globalPermissionGrants"]["allow"] = new_allow
            _atomic_write_text(cfg_path, json.dumps(cfg_data, ensure_ascii=False, indent=2) + "\n", prefix=".config-fix-batch-")
            invalidate_manage_inventory_cache()
            return 200, {"ok": True, "action": "remove_stale_permissions_batch", "removedCount": len(removed), "removedEntries": removed, "remainingCount": len(new_allow), "backupPath": str(bfile), "message": f"Backed up config.json and removed {len(removed)} stale allowlist grant(s)"}
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            return 500, {"ok": False, "error": f"Failed to clean allowlist batch: {exc}"}

    def fix_audit_finding(self, fix_action: str, fix_payload: Dict[str, Any], workspaces: Sequence[WorkspaceNode]) -> Tuple[int, Dict[str, Any]]:
        action = (fix_action or "").strip()
        payload = fix_payload if isinstance(fix_payload, dict) else {}

        if action == "remove_stale_permissions_batch":
            return self.remove_stale_permissions_batch(raw_path=str(payload.get("path") or "").strip(), grant_entries=payload.get("grantEntries") if isinstance(payload.get("grantEntries"), list) else None, confirm=payload.get("confirm") is True)

        if action == "remove_dangling_symlink":
            p = pathlib.Path(str(payload.get("path") or "").strip())
            if not self._is_allowed_dangling_symlink(p, workspaces):
                return 403, {"ok": False, "error": "Path is not within the allowlisted symlink repair directories."}
            try:
                if not p.is_symlink():
                    return 400, {"ok": False, "error": "Target is not a symlink; deletion rejected."}
                if p.exists():
                    return 400, {"ok": False, "error": "Symlink points to a valid target (not dangling); deletion rejected."}
                bfile = self._new_backup_dir("fix-symlink") / "removed-symlink.json"
                bfile.write_text(json.dumps({"action": action, "path": str(p), "target": os.readlink(str(p)), "removedAt": _utc_now()}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                p.unlink()
                return 200, {"ok": True, "action": action, "message": f"Removed dangling symlink: {display_path(p, self.home_dir)}", "backupPath": str(bfile)}
            except OSError as exc:
                return 500, {"ok": False, "error": f"Removal failed: {exc}"}

        if action == "remove_stale_project":
            rp = str(payload.get("path") or "").strip()
            if not rp or "\x00" in rp or not rp.startswith("/") or ".." in (p := pathlib.Path(rp)).parts:
                return 403, {"ok": False, "error": "Invalid project config path."}
            if os.path.dirname(os.path.realpath(rp)) != os.path.realpath(str(self.gemini_dir / "config" / "projects")) or p.suffix.lower() != ".json":
                return 403, {"ok": False, "error": "Only stale project entries under ~/.gemini/config/projects/*.json can be removed."}
            if not p.is_file():
                return 404, {"ok": False, "error": "Project config file not found."}
            try:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                resources = ((data.get("projectResources") or {}).get("resources")) if isinstance(data, dict) else []
                has_missing = any(
                    isinstance(r, dict) and isinstance(uri := (r.get("folderUri") or ((r.get("gitFolder") or {}).get("folderUri") if isinstance(r.get("gitFolder"), dict) else None)), str)
                    and (td := uri_to_path(uri)) is not None and not td.exists()
                    for r in (resources if isinstance(resources, list) else ())
                )
                if not has_missing:
                    return 400, {"ok": False, "error": "Project directory still exists (not stale); removal rejected."}
                bfile = self._new_backup_dir("fix-project") / p.name
                shutil.copy2(str(p), str(bfile))
                p.unlink()
                return 200, {"ok": True, "action": action, "message": f"Backed up and removed stale project config: {p.name}", "backupPath": str(bfile)}
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                return 500, {"ok": False, "error": f"Failed to remove stale project: {exc}"}

        if action == "remove_stale_permission":
            rp, ge = str(payload.get("path") or "").strip(), payload.get("grantEntry")
            if not isinstance(ge, str) or not ge.strip():
                return 400, {"ok": False, "error": "Missing grantEntry to remove."}
            cfg_path = self.gemini_dir / "config" / "config.json"
            if not rp or os.path.realpath(rp) != os.path.realpath(str(cfg_path)):
                return 403, {"ok": False, "error": "Only the global allowlist in ~/.gemini/config/config.json can be edited."}
            if not cfg_path.is_file():
                return 404, {"ok": False, "error": "config.json not found."}
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
                allow = (((cfg.get("userSettings") or {}).get("globalPermissionGrants") or {}).get("allow")) if isinstance(cfg, dict) else None
                if not isinstance(allow, list) or ge not in allow:
                    return 404, {"ok": False, "error": "Grant entry not found in allowlist (may already be removed)."}
                bfile = self._new_backup_dir("fix-permission") / "config.json"
                shutil.copy2(str(cfg_path), str(bfile))
                cfg["userSettings"]["globalPermissionGrants"]["allow"] = [x for x in allow if x != ge]
                _atomic_write_text(cfg_path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", prefix=".config-fix-")
                return 200, {"ok": True, "action": action, "message": "Backed up config.json and removed the stale allowlist grant", "backupPath": str(bfile)}
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                return 500, {"ok": False, "error": f"Failed to clean allowlist: {exc}"}

        if action == "fix_manifest_tilde_path":
            rm, rp = str(payload.get("manifestPath") or "").strip(), str(payload.get("rawPath") or "").strip()
            gm = self.gemini_dir / "config" / "skills.json"
            if not rm or os.path.realpath(rm) != os.path.realpath(str(gm)):
                return 403, {"ok": False, "error": "Only unexpanded paths in ~/.gemini/config/skills.json can be fixed."}
            if not rp or not (rp == "~" or rp.startswith("~/")):
                return 400, {"ok": False, "error": "Missing tilde rawPath to expand."}
            if not gm.is_file():
                return 404, {"ok": False, "error": "skills.json not found."}
            try:
                data = json.loads(gm.read_text(encoding="utf-8", errors="replace"))
                entries = data.get("entries") if isinstance(data, dict) else None
                if not isinstance(entries, list):
                    return 400, {"ok": False, "error": "skills.json is missing a valid entries array."}
                exp_abs, changed, new_e = str(expand_home_path(rp, self.home_dir)), False, []
                for e in entries:
                    if isinstance(e, dict) and str(e.get("path") or "").strip() == rp:
                        new_e.append({**e, "path": exp_abs})
                        changed = True
                    elif isinstance(e, str) and e.strip() == rp:
                        new_e.append(exp_abs)
                        changed = True
                    else:
                        new_e.append(e)
                if not changed:
                    return 404, {"ok": False, "error": f"Path entry not found in skills.json: {rp}"}
                bfile = self._new_backup_dir("fix-manifest-tilde") / "skills.json"
                shutil.copy2(str(gm), str(bfile))
                data["entries"] = new_e
                _atomic_write_text(gm, json.dumps(data, ensure_ascii=False, indent=2) + "\n", prefix=".skills-fix-")
                return 200, {"ok": True, "action": action, "message": f"Expanded {rp} to absolute path {exp_abs}", "backupPath": str(bfile)}
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                return 500, {"ok": False, "error": f"Failed to fix manifest path: {exc}"}

        if action == "migrate_skill_symlink_to_manifest":
            rm, rs, rc = str(payload.get("manifestPath") or "").strip(), str(payload.get("symlinkPath") or "").strip(), str(payload.get("canonicalPath") or "").strip()
            if not rm or "\x00" in rm or ".." in (mp := pathlib.Path(rm)).parts:
                return 403, {"ok": False, "error": "Invalid migration target path."}
            try:
                canon_dir = self._validate_canonical_skill_dir(rc, workspaces=workspaces)
            except (ValueError, FileNotFoundError, PermissionError) as exc:
                return 400, {"ok": False, "error": str(exc)}
            try:
                bdir = self._new_backup_dir(f"migrate-{canon_dir.name}")
                if os.path.realpath(rm) == os.path.realpath(str(self.gemini_dir / "config" / "skills.json")):
                    self._update_skills_manifest(mp, str(canon_dir.parent), canon_dir.name, add=True, backup_dir=bdir)
                    note = ""
                    if rs and (sp := pathlib.Path(rs)).is_symlink() and os.path.realpath(rs) == os.path.realpath(str(canon_dir)):
                        if _is_bridged_dir(self.home_dir / ".claude" / "skills", self.global_agents_dir / "skills"):
                            note = " (kept symlink for Claude Code bridge)"
                        else:
                            (bdir / "migrated-symlink.json").write_text(json.dumps({"symlinkPath": rs, "target": os.readlink(rs)}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                            sp.unlink()
                            note = " (removed redundant symlink)"
                    return 200, {"ok": True, "action": action, "message": f"Declared {canon_dir.name} in {display_path(mp, self.home_dir)}{note}", "backupPath": str(bdir)}
                if not rs:
                    return 400, {"ok": False, "error": "Missing workspace symlinkPath to migrate."}
                sp = pathlib.Path(rs)
                if not self._is_allowed_dangling_symlink(sp, workspaces):
                    return 403, {"ok": False, "error": "Symlink path is outside discovered workspaces."}
                if not sp.is_symlink():
                    return 400, {"ok": False, "error": "Target is not a symlink; migration unnecessary."}
                (bdir / "migrated-symlink.json").write_text(json.dumps({"action": action, "symlinkPath": rs, "target": os.readlink(rs), "canonicalPath": str(canon_dir)}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                ok_cp, note = self._sync_managed_copy(canon_dir, sp, sp.name, overwrite=True)
                if not ok_cp:
                    return 400, {"ok": False, "error": note or "Failed to create managed workspace copy."}
                if mp.is_file():
                    self._update_skills_manifest(mp, str(canon_dir.parent), canon_dir.name, add=False, backup_dir=bdir)
                return 200, {"ok": True, "action": action, "message": f"Converted {sp.name} into managed workspace copy: {display_path(sp, self.home_dir)}", "backupPath": str(bdir)}
            except OSError as exc:
                return 500, {"ok": False, "error": f"Migration failed: {exc}"}

        return 400, {"ok": False, "error": f"Unsupported fix action: {action}"}

    def export_bundle(self, workspaces: Sequence[WorkspaceNode]) -> Dict[str, Any]:
        inv = self.get_manage_inventory(workspaces, {}, [])
        portable, linked = [], []
        for sk in inv["skills"]:
            mounts = sk.get("mounts") or []
            scopes = {
                "global": any(m.get("scope") == "global" for m in mounts),
                "workspaceNames": sorted({str(m.get("workspaceLabel") or "") for m in mounts if m.get("scope") == "workspace" and m.get("workspaceLabel")}),
                "subdirs": [{"workspaceName": wn, "relDir": rd} for wn, rd in sorted({(str(m.get("workspaceLabel") or ""), str(m.get("relDir") or "")) for m in mounts if m.get("scope") == "subdir" and m.get("workspaceLabel") and m.get("relDir")})],
            }
            agents = sorted({str(m.get("agent") or "antigravity") for m in mounts if not m.get("sharedViaBridge")}) or ["antigravity"]
            surl, skind = str(sk.get("sourceUrl") or "").strip(), str(sk.get("sourceKind") or "manual")
            sub = str(self._read_sidecar_dict(pathlib.Path(sk["canonicalPath"])).get("subpath") or "") if sk.get("canonicalPath") else ""
            is_pg = bool(sk.get("storeManaged")) and skind == "github" and surl.startswith(("https://", "http://"))
            is_pu = bool(sk.get("storeManaged")) and skind == "url" and not sub and surl.startswith(("https://", "http://"))
            if is_pg or is_pu:
                portable.append({"slug": sk["slug"], "source": surl, "sourceKind": "github" if is_pg else "url", "scopes": scopes, "agents": agents})
            else:
                notes_by_kind = {
                    "upload": "Imported from local upload; re-upload package or bind a remote URL on another machine",
                    "url": "Imported from a multi-skill remote archive; re-select from the original URL on another machine",
                    "local": "Imported from a local directory; sync the source repo first before importing on another machine",
                }
                note = notes_by_kind.get(skind, "Local symlink or project-authored skill; sync its Git repository on another machine") if sk.get("storeManaged") else "Local symlink or project-authored skill; sync its Git repository on another machine"
                linked.append({"slug": sk["slug"], "note": note, "scopes": scopes})
        return {"ok": True, "filename": "agent-lens-bundle.json", "portableCount": len(portable), "linkedCount": len(linked), "bundle": {"schemaVersion": 1, "kind": "agent-lens-bundle", "exportedAt": _utc_now(), "skills": portable, "linkedLocalSkills": linked}}

    def import_bundle(self, bundle_data: Any, workspaces: Sequence[WorkspaceNode], dry_run: bool = True, overwrite: bool = False) -> Dict[str, Any]:
        if not isinstance(bundle_data, dict):
            return {"ok": False, "error": "Invalid bundle format: expected a JSON object."}
        if bundle_data.get("kind") != "agent-lens-bundle":
            return {"ok": False, "error": 'Bundle kind mismatch: expected kind = "agent-lens-bundle".'}
        if bundle_data.get("schemaVersion") != 1:
            return {"ok": False, "error": "Unsupported bundle schemaVersion (only version 1 is supported)."}
        if not isinstance(raw_skills := bundle_data.get("skills"), list):
            return {"ok": False, "error": "Bundle is missing the skills array."}

        ws_exact, ws_low = {w["label"]: w for w in workspaces}, {w["label"].lower(): w for w in workspaces}
        resolve_ws = lambda name: ws_exact.get(name) or ws_low.get(name.lower())
        linked_notes = [{"slug": str(lk["slug"]), "note": str(lk.get("note") or "Local symlink or project-authored skill; sync its Git repository on another machine"), "scopes": lk.get("scopes") if isinstance(lk.get("scopes"), dict) else {}} for lk in (bundle_data.get("linkedLocalSkills") if isinstance(bundle_data.get("linkedLocalSkills"), list) else ()) if isinstance(lk, dict) and lk.get("slug")]

        plan, resolved, all_skipped = [], [], set()
        for entry in raw_skills:
            if not isinstance(entry, dict) or not (src := str(entry.get("source") or "").strip()) or not (slug := safe_slug(str(entry.get("slug") or ""))):
                continue
            rs = entry.get("scopes") if isinstance(entry.get("scopes"), dict) else {}
            want_g = bool(rs.get("global", False))
            agents = self._normalize_agents(entry.get("agents") if isinstance(entry.get("agents"), list) else ["antigravity"])
            m_ids, m_names, e_skip, m_subs = [], [], [], []
            for wn_r in (rs.get("workspaceNames") if isinstance(rs.get("workspaceNames"), list) else ()):
                if not (wn := str(wn_r or "").strip()):
                    continue
                if (ws := resolve_ws(wn)) is not None:
                    if ws["id"] not in m_ids:
                        m_ids.append(ws["id"])
                        m_names.append(ws["label"])
                else:
                    if wn not in e_skip:
                        e_skip.append(wn)
                    all_skipped.add(wn)
            for sd in (rs.get("subdirs") if isinstance(rs.get("subdirs"), list) else ()):
                if not isinstance(sd, dict) or not (wn := str(sd.get("workspaceName") or "").strip()) or not (rd := str(sd.get("relDir") or "").strip().strip("/")):
                    continue
                if (ws := resolve_ws(wn)) is None:
                    if wn not in e_skip:
                        e_skip.append(wn)
                    all_skipped.add(wn)
                    continue
                try:
                    _validate_clean_rel_dir(pathlib.Path(ws["fullPath"]), rd)
                    m_subs.append({"workspaceId": ws["id"], "relDir": rd})
                    if ws["label"] not in m_names:
                        m_names.append(ws["label"])
                except ValueError:
                    lbl = f"{wn}/{rd}"
                    if lbl not in e_skip:
                        e_skip.append(lbl)
                    all_skipped.add(lbl)
            st = ("will_update" if overwrite else "already_installed") if (self.store_dir / slug / "SKILL.md").is_file() else "will_install"
            plan.append({"slug": slug, "source": src, "status": st, "matchedWorkspaces": m_names, "skippedWorkspaces": e_skip, "global": want_g, "agents": agents})
            resolved.append({"slug": slug, "source": src, "status": st, "scopes": {"global": want_g, "workspaceIds": m_ids, "subdirs": m_subs}, "agents": agents})

        if dry_run:
            return {"ok": True, "dryRun": True, "plan": plan, "linkedLocalNotes": linked_notes, "skippedWorkspaces": sorted(all_skipped)}
        installed, updated, skipped, errors, bdirs = [], [], [], [], []
        for it in resolved:
            slug, st = it["slug"], it["status"]
            if st == "already_installed":
                cdir = self.store_dir / slug
                desired, _ = self._compute_desired_targets(slug, it["scopes"], it["agents"], workspaces)
                self._project_targets(desired, cdir, cdir.name, slug, overwrite=False)
                skipped.append(slug)
                continue
            res = self.install_skill(it["source"], it["scopes"], it["agents"], workspaces, overwrite=(st == "will_update"))
            if res.get("ok"):
                (updated if st == "will_update" else installed).append(slug)
                if res.get("backupDir"):
                    bdirs.append(str(res["backupDir"]))
            else:
                errors.append(f"{slug}: {res.get('error') or 'Install failed'}")
        return {"ok": len(errors) == 0, "dryRun": False, "installed": installed, "updated": updated, "skipped": skipped, "skippedWorkspaces": sorted(all_skipped), "errors": errors, "backupDirs": bdirs}


_ORIG_RUN_GIT_SAFE = SkillManager._run_git_safe
