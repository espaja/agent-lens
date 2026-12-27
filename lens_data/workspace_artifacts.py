"""Strictly read-only parser and 4-CLI correlator for repo-local `.agent-artifacts/`.

Zero writes to target workspaces, zero writes to agent settings, and zero task execution.
Enforces O_NOFOLLOW symlink containment, bounded file/line reads, secret-path blocklists,
linear O(N) secret redaction (`scrub_sensitive_text`), and stat-sig `parse_cache` (valid
parses only; errors and tampered records are NEVER cached).
"""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import hmac
import json
import os
import pathlib
import re
import stat
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .parse_cache import cache_get, cache_put, file_stat_sig
from .schema import parse_iso_timestamp, scrub_sensitive_text, ts_to_iso


def _resolve_repo_common_dir(repo_dir: str) -> Tuple[str, str]:
    """Lazy wrapper around `goals.worktrees.resolve_repo_common_dir` to avoid package import cycles."""
    from .goals.worktrees import resolve_repo_common_dir

    return resolve_repo_common_dir(repo_dir)

ARTIFACT_SCHEMA_VERSION = 1
ARTIFACT_DIR_NAME = ".agent-artifacts"
VERIFIER_PRODUCER = "agent-artifacts/verify"

TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
TASK_TAG_RE = re.compile(r"\[task:([a-z0-9][a-z0-9._-]{0,63})\]", re.IGNORECASE)
GOAL_TAG_RE = re.compile(r"\[goal:([A-Za-z0-9][A-Za-z0-9._-]{0,63})\]", re.IGNORECASE)

MAX_ARTIFACT_FILE_BYTES = 256 * 1024
MAX_HANDOFF_LINES = 5000
MAX_HANDOFF_LINE_BYTES = 64 * 1024
MAX_HANDOFF_TOTAL_BYTES = 4 * 1024 * 1024
MAX_DELIVERABLE_FILES = 256
MAX_EVIDENCE_FILES_PER_TASK = 200
HANDOFF_TIME_WINDOW_SEC = 6 * 3600.0
CANDIDATE_PRE_WINDOW_SEC = 3600.0
CANDIDATE_POST_WINDOW_SEC = 24 * 3600.0

EVIDENCE_HASH_KEYS: Tuple[str, ...] = (
    "schemaVersion",
    "runId",
    "taskId",
    "ts",
    "producer",
    "command",
    "cwd",
    "branch",
    "headSha",
    "dirtyFilesCount",
    "exitCode",
    "passed",
    "durationMs",
    "stdoutTail",
    "stderrTail",
)

VALID_HANDOFF_STATUSES = frozenset({
    "in_progress",
    "ready_for_handoff",
    "blocked",
    "done",
})

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")

_SECRET_NAME_PATTERNS = (
    ".env",
    ".env.*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_ecdsa",
    "id_dsa",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*secret*",
    "*credential*",
    "oauth_creds.json",
    "token.json",
    "auth.json",
    "service-account*.json",
)
_BLOCKED_DIR_PARTS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".git"})

_PARSE_CACHE_NAMESPACE = "workspace_artifacts"
_PARSE_CACHE_VERSION = "v1"

_APP_TO_PROVIDER = {
    "antigravity": "antigravity",
    "antigravity cli": "antigravity",
    "antigravity ide": "antigravity",
    "claude": "claude",
    "claude code": "claude",
    "codex": "codex",
    "pi": "pi",
}


def _norm_provider(raw: Any) -> str:
    low = str(raw or "").strip().lower()
    if low in _APP_TO_PROVIDER:
        return _APP_TO_PROVIDER[low]
    if low.startswith("antigravity"):
        return "antigravity"
    if low.startswith("claude"):
        return "claude"
    if low.startswith("codex"):
        return "codex"
    if low.startswith("pi"):
        return "pi"
    return low or "unknown"


def _canonical_sid(provider: str, raw_sid: Any) -> str:
    p = _norm_provider(provider)
    s = str(raw_sid or "").strip()
    if not s:
        return ""
    low = s.lower()
    if p and low.startswith(f"{p}:"):
        return s[len(p) + 1 :]
    if ":" in s:
        pref, rest = s.split(":", 1)
        if pref.lower() in ("claude", "codex", "pi", "antigravity", "codem") and rest.strip():
            return rest.strip()
    return s


def _display_sid(provider: str, raw_sid: Any) -> str:
    p = _norm_provider(provider)
    core = _canonical_sid(p, raw_sid)
    if not core:
        return ""
    if p in ("claude", "codex", "pi"):
        return f"{p}:{core}"
    return core


def _is_within_root(target_real: str, root_real: str) -> bool:
    if not target_real or not root_real:
        return False
    norm = root_real.rstrip(os.sep)
    return target_real == norm or target_real.startswith(norm + os.sep)


def _is_secret_or_blocked_path(path_obj: pathlib.Path) -> bool:
    if any(part.lower() in _BLOCKED_DIR_PARTS for part in path_obj.parts):
        return True
    name_low = path_obj.name.lower()
    return any(fnmatch.fnmatch(name_low, pat) for pat in _SECRET_NAME_PATTERNS)


def _check_no_symlink_chain(target: pathlib.Path, root_real: pathlib.Path) -> Tuple[bool, str]:
    """Verify no path component strictly under `root_real` (up to `target`) is a symlink and target stays contained."""
    target_str = str(target)
    if "\x00" in target_str:
        return False, "invalid_path"
    try:
        rel = target.relative_to(root_real)
    except ValueError:
        return False, "path_escapes_root"

    cur = root_real
    for part in rel.parts:
        if part in ("", ".", ".."):
            return False, "path_escapes_root"
        cur = cur / part
        try:
            st = os.lstat(str(cur))
        except FileNotFoundError:
            return False, "not_found"
        except OSError as exc:
            return False, f"os_error:{type(exc).__name__}"
        if stat.S_ISLNK(st.st_mode):
            return False, "symlink_rejected"

    try:
        resolved = os.path.realpath(str(target))
    except OSError as exc:
        return False, f"os_error:{type(exc).__name__}"
    if not _is_within_root(resolved, str(root_real)):
        return False, "path_escapes_root"
    return True, ""


def _safe_open_regular_fd(
    path_obj: pathlib.Path,
    root_real: pathlib.Path,
) -> Tuple[Optional[int], Optional[os.stat_result], str]:
    """Open a regular non-symlink file strictly contained under `root_real` using O_NOFOLLOW."""
    if "\x00" in str(path_obj):
        return None, None, "invalid_path"
    if _is_secret_or_blocked_path(path_obj):
        return None, None, "secret_path_blocked"

    ok_chain, chain_err = _check_no_symlink_chain(path_obj, root_real)
    if not ok_chain:
        return None, None, chain_err

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path_obj), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, "symlink_rejected"
        if exc.errno == errno.ENOENT:
            return None, None, "not_found"
        return None, None, f"os_error:{type(exc).__name__}"

    try:
        fst = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        return None, None, f"os_error:{type(exc).__name__}"

    if not stat.S_ISREG(fst.st_mode):
        os.close(fd)
        return None, None, "not_regular_file"

    return fd, fst, ""


def _safe_read_regular_bytes(
    path_obj: pathlib.Path,
    root_real: pathlib.Path,
    *,
    max_bytes: int = MAX_ARTIFACT_FILE_BYTES,
) -> Tuple[Optional[bytes], Optional[os.stat_result], str]:
    fd, fst, err = _safe_open_regular_fd(path_obj, root_real)
    if err or fd is None or fst is None:
        return None, None, err or "open_failed"
    try:
        if fst.st_size > max_bytes:
            return None, fst, "file_too_large"
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError as exc:
        return None, None, f"os_error:{type(exc).__name__}"

    if len(raw) > max_bytes:
        return None, fst, "file_too_large"
    if b"\x00" in raw:
        return None, fst, "binary_file_rejected"
    return raw, fst, ""


def compute_evidence_output_sha256(raw_obj: Mapping[str, Any]) -> Tuple[Optional[str], List[str]]:
    """Compute exact SHA-256 hex digest over the 15 canonical evidence keys."""
    missing = [k for k in EVIDENCE_HASH_KEYS if k not in raw_obj]
    if missing:
        return None, missing
    canonical = {k: raw_obj[k] for k in EVIDENCE_HASH_KEYS}
    try:
        encoded = json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None, ["non_serializable_canonical_fields"]
    return hashlib.sha256(encoded).hexdigest(), []


def verify_evidence_record(
    raw_obj: Mapping[str, Any],
    *,
    rel_path: str = "",
    full_path: str = "",
    expected_task_id: str = "",
) -> Dict[str, Any]:
    """Validate script-produced evidence integrity (`producer` + 15-field `outputSha256`) and redact text fields."""
    issues: List[str] = []

    schema_ver = raw_obj.get("schemaVersion")
    if isinstance(schema_ver, bool) or schema_ver != ARTIFACT_SCHEMA_VERSION:
        issues.append("unsupported_schema_version")

    producer = str(raw_obj.get("producer") or "")
    producer_valid = producer == VERIFIER_PRODUCER
    if not producer_valid:
        issues.append("untrusted_producer")

    expected_sha, missing_keys = compute_evidence_output_sha256(raw_obj)
    if missing_keys:
        issues.append("missing_canonical_fields")

    raw_recorded_sha = raw_obj.get("outputSha256")
    recorded_sha = str(raw_recorded_sha).strip() if isinstance(raw_recorded_sha, str) else ""
    hash_valid = bool(
        expected_sha is not None
        and _HEX64_RE.fullmatch(recorded_sha)
        and hmac.compare_digest(recorded_sha.lower(), expected_sha.lower())
    )
    if not hash_valid:
        issues.append("output_sha256_mismatch")

    raw_exit = raw_obj.get("exitCode")
    exit_code: Optional[int] = raw_exit if isinstance(raw_exit, int) and not isinstance(raw_exit, bool) else None
    raw_passed = raw_obj.get("passed")
    claimed_passed: Optional[bool] = raw_passed if isinstance(raw_passed, bool) else None
    exit_consistent = (
        exit_code is not None
        and claimed_passed is not None
        and (claimed_passed == (exit_code == 0))
    )
    if not exit_consistent:
        issues.append("exit_code_passed_mismatch")

    task_id = str(raw_obj.get("taskId") or "").strip()
    if expected_task_id and task_id != expected_task_id:
        issues.append("task_id_path_mismatch")

    integrity_valid = len(issues) == 0
    tampered = bool((not hash_valid) or (not exit_consistent) or bool(missing_keys) or ("task_id_path_mismatch" in issues))
    # Never infer or report a passed run unless integrity verification succeeded completely
    verified_passed = bool(integrity_valid and claimed_passed is True and exit_code == 0)

    raw_cmd = raw_obj.get("command")
    cmd_list = (
        [scrub_sensitive_text(str(arg))[:512] for arg in raw_cmd[:128]]
        if isinstance(raw_cmd, list)
        else []
    )
    raw_cmd_str = raw_obj.get("commandStr")
    if isinstance(raw_cmd_str, str) and raw_cmd_str.strip():
        cmd_str = scrub_sensitive_text(raw_cmd_str.strip())[:1024]
    else:
        cmd_str = scrub_sensitive_text(" ".join(cmd_list))[:1024]

    raw_dirty = raw_obj.get("dirtyFilesCount")
    dirty_cnt = raw_dirty if isinstance(raw_dirty, int) and not isinstance(raw_dirty, bool) else None
    raw_dur = raw_obj.get("durationMs")
    dur_ms = raw_dur if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) else None

    ts_str = str(raw_obj.get("ts") or "")
    ts_epoch = parse_iso_timestamp(ts_str) or 0.0

    return {
        "schemaVersion": schema_ver,
        "runId": str(raw_obj.get("runId") or ""),
        "taskId": task_id,
        "ts": ts_str,
        "tsEpoch": ts_epoch,
        "producer": producer,
        "producerValid": producer_valid,
        "command": cmd_list,
        "commandStr": cmd_str,
        "cwd": scrub_sensitive_text(str(raw_obj.get("cwd") or ""))[:512],
        "branch": scrub_sensitive_text(str(raw_obj.get("branch") or ""))[:160],
        "headSha": str(raw_obj.get("headSha") or "")[:64],
        "dirtyFilesCount": dirty_cnt,
        "exitCode": exit_code,
        "passed": verified_passed,
        "claimedPassed": claimed_passed,
        "durationMs": dur_ms,
        "stdoutTail": scrub_sensitive_text(str(raw_obj.get("stdoutTail") or ""))[:4096],
        "stderrTail": scrub_sensitive_text(str(raw_obj.get("stderrTail") or ""))[:4096],
        "outputSha256": recorded_sha,
        "expectedSha256": expected_sha or "",
        "hashValid": hash_valid,
        "integrityValid": integrity_valid,
        "tampered": tampered,
        "integrityIssues": issues,
        "agent": str(raw_obj.get("agent") or ""),
        "sessionId": str(raw_obj.get("sessionId") or ""),
        "relPath": rel_path,
        "path": full_path,
    }


def _summarize_markdown_text(text: str, *, rel_path: str, full_path: str, mtime_ts: float, size_bytes: int) -> Dict[str, Any]:
    scrubbed = scrub_sensitive_text(text)
    lines = scrubbed.splitlines()
    title = ""
    headings: List[str] = []
    excerpt_lines: List[str] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        hm = _HEADING_RE.match(ln)
        if hm:
            htxt = hm.group(2).strip()[:160]
            if len(hm.group(1)) == 1 and not title:
                title = htxt
            if len(headings) < 16:
                headings.append(htxt)
        if len(excerpt_lines) < 12:
            excerpt_lines.append(s[:240])
    excerpt = "\n".join(excerpt_lines)[:1200]
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
    return {
        "exists": True,
        "relPath": rel_path,
        "path": full_path,
        "title": title,
        "headings": headings,
        "excerpt": excerpt,
        "lineCount": len(lines),
        "sizeBytes": size_bytes,
        "updatedAt": ts_to_iso(mtime_ts) if mtime_ts > 0 else "",
        "updatedTs": mtime_ts,
        "sha256": digest,
        "error": "",
    }


def _read_markdown_summary(
    path_obj: pathlib.Path,
    root_real: pathlib.Path,
    *,
    rel_path: str,
    home_dir: pathlib.Path,
    diagnostics: Dict[str, Any],
) -> Dict[str, Any]:
    empty = {
        "exists": False,
        "relPath": rel_path,
        "path": str(path_obj),
        "title": "",
        "headings": [],
        "excerpt": "",
        "lineCount": 0,
        "sizeBytes": 0,
        "updatedAt": "",
        "updatedTs": 0.0,
        "sha256": "",
        "error": "",
    }
    if _is_secret_or_blocked_path(path_obj):
        diagnostics["secretPathRejections"].append(rel_path)
        empty["error"] = "secret_path_blocked"
        return empty

    ok_chain, chain_err = _check_no_symlink_chain(path_obj, root_real)
    if not ok_chain:
        if chain_err == "not_found":
            return empty
        if chain_err in ("symlink_rejected", "path_escapes_root"):
            diagnostics["symlinkRejections"].append(rel_path)
        else:
            diagnostics["errors"].append(f"{rel_path}:{chain_err}")
        empty["error"] = chain_err
        return empty

    stat_sig = file_stat_sig(path_obj)
    cache_key = f"md:{os.path.realpath(str(path_obj))}"
    if stat_sig is not None:
        cached = cache_get(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig)
        if isinstance(cached, dict) and cached.get("exists") is True and not cached.get("error"):
            return cached

    raw, fst, err = _safe_read_regular_bytes(path_obj, root_real, max_bytes=MAX_ARTIFACT_FILE_BYTES)
    if err or raw is None or fst is None:
        if err == "not_found":
            return empty
        if err in ("symlink_rejected", "path_escapes_root"):
            diagnostics["symlinkRejections"].append(rel_path)
        elif err == "secret_path_blocked":
            diagnostics["secretPathRejections"].append(rel_path)
        else:
            diagnostics["errors"].append(f"{rel_path}:{err}")
        empty["error"] = err or "read_failed"
        return empty

    text = raw.decode("utf-8", errors="replace")
    summary = _summarize_markdown_text(
        text,
        rel_path=rel_path,
        full_path=str(path_obj),
        mtime_ts=float(fst.st_mtime),
        size_bytes=int(fst.st_size),
    )
    if stat_sig is not None:
        cache_put(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig, summary)
    return summary


def _parse_manifest(
    manifest_path: pathlib.Path,
    root_real: pathlib.Path,
    *,
    home_dir: pathlib.Path,
    diagnostics: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    rel_path = f"{ARTIFACT_DIR_NAME}/manifest.json"
    ok_chain, chain_err = _check_no_symlink_chain(manifest_path, root_real)
    if not ok_chain:
        if chain_err == "not_found":
            diagnostics["warnings"].append("manifest_missing")
            return None
        if chain_err in ("symlink_rejected", "path_escapes_root"):
            diagnostics["symlinkRejections"].append(rel_path)
        else:
            diagnostics["errors"].append(f"{rel_path}:{chain_err}")
        return None

    stat_sig = file_stat_sig(manifest_path)
    cache_key = f"manifest:{os.path.realpath(str(manifest_path))}"
    if stat_sig is not None:
        cached = cache_get(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig)
        if isinstance(cached, dict) and cached.get("schemaVersion") == ARTIFACT_SCHEMA_VERSION:
            return cached

    raw, _fst, err = _safe_read_regular_bytes(manifest_path, root_real, max_bytes=MAX_ARTIFACT_FILE_BYTES)
    if err or raw is None:
        if err in ("symlink_rejected", "path_escapes_root"):
            diagnostics["symlinkRejections"].append(rel_path)
        elif err == "secret_path_blocked":
            diagnostics["secretPathRejections"].append(rel_path)
        elif err != "not_found":
            diagnostics["errors"].append(f"{rel_path}:{err}")
        return None

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        diagnostics["errors"].append(f"{rel_path}:invalid_json")
        return None
    if not isinstance(parsed, dict):
        diagnostics["errors"].append(f"{rel_path}:expected_json_object")
        return None

    schema_ver = parsed.get("schemaVersion")
    if isinstance(schema_ver, bool) or schema_ver != ARTIFACT_SCHEMA_VERSION:
        diagnostics["errors"].append(f"{rel_path}:unsupported_schema_version")

    raw_delivs = parsed.get("canonicalDeliverables")
    canon_delivs: Any
    if isinstance(raw_delivs, dict):
        canon_delivs = {
            scrub_sensitive_text(str(k))[:120]: scrub_sensitive_text(str(v))[:512]
            for k, v in raw_delivs.items()
            if isinstance(k, str)
        }
    elif isinstance(raw_delivs, list):
        canon_delivs = [scrub_sensitive_text(str(x))[:512] for x in raw_delivs[:128]]
    else:
        canon_delivs = {}

    active_tid = str(parsed.get("activeTaskId") or "").strip()
    if active_tid and not TASK_ID_RE.fullmatch(active_tid):
        diagnostics["warnings"].append(f"invalid_active_task_id:{active_tid[:40]}")
        active_tid = ""

    manifest = {
        "schemaVersion": schema_ver,
        "workspaceId": scrub_sensitive_text(str(parsed.get("workspaceId") or ""))[:128],
        "workspaceRoot": scrub_sensitive_text(str(parsed.get("workspaceRoot") or "."))[:512],
        "artifactDir": scrub_sensitive_text(str(parsed.get("artifactDir") or ARTIFACT_DIR_NAME))[:256],
        "gitMode": str(parsed.get("gitMode") or ""),
        "gateMode": str(parsed.get("gateMode") or ""),
        "activeTaskId": active_tid,
        "canonicalDeliverables": canon_delivs,
        "createdAt": str(parsed.get("createdAt") or ""),
        "updatedAt": str(parsed.get("updatedAt") or ""),
        "path": str(manifest_path),
        "relPath": rel_path,
    }
    if not isinstance(schema_ver, bool) and schema_ver == ARTIFACT_SCHEMA_VERSION and stat_sig is not None:
        cache_put(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig, manifest)
    return manifest


def _inventory_deliverables(
    deliv_dir: pathlib.Path,
    root_real: pathlib.Path,
    *,
    task_id: str,
    diagnostics: Dict[str, Any],
) -> List[Dict[str, Any]]:
    rel_dir = f"{ARTIFACT_DIR_NAME}/tasks/{task_id}/deliverables"
    ok_chain, chain_err = _check_no_symlink_chain(deliv_dir, root_real)
    if not ok_chain:
        if chain_err in ("symlink_rejected", "path_escapes_root"):
            diagnostics["symlinkRejections"].append(rel_dir)
        return []
    try:
        st_dir = os.lstat(str(deliv_dir))
        if not stat.S_ISDIR(st_dir.st_mode):
            return []
    except OSError:
        return []

    items: List[Dict[str, Any]] = []
    stack = [deliv_dir]
    while stack and len(items) < MAX_DELIVERABLE_FILES:
        cur = stack.pop()
        try:
            children = sorted(cur.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            diagnostics["errors"].append(f"{rel_dir}:os_error:{type(exc).__name__}")
            continue
        for ch in children:
            try:
                rel_p = ch.relative_to(root_real).as_posix()
            except ValueError:
                continue
            try:
                lst = os.lstat(str(ch))
            except OSError:
                continue
            if stat.S_ISLNK(lst.st_mode):
                diagnostics["symlinkRejections"].append(rel_p)
                continue
            if _is_secret_or_blocked_path(ch):
                diagnostics["secretPathRejections"].append(rel_p)
                continue
            if stat.S_ISDIR(lst.st_mode):
                stack.append(ch)
            elif stat.S_ISREG(lst.st_mode):
                items.append({
                    "name": ch.name,
                    "relPath": rel_p,
                    "path": str(ch),
                    "sizeBytes": int(lst.st_size),
                    "updatedAt": ts_to_iso(float(lst.st_mtime)),
                    "updatedTs": float(lst.st_mtime),
                })
                if len(items) >= MAX_DELIVERABLE_FILES:
                    diagnostics["warnings"].append(f"deliverables_truncated:{task_id}")
                    break
    items.sort(key=lambda d: d["relPath"])
    return items


def _parse_handoffs_jsonl(
    handoffs_path: pathlib.Path,
    root_real: pathlib.Path,
    *,
    home_dir: pathlib.Path,
    diagnostics: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], bool]:
    rel_path = f"{ARTIFACT_DIR_NAME}/handoffs.jsonl"
    ok_chain, chain_err = _check_no_symlink_chain(handoffs_path, root_real)
    if not ok_chain:
        if chain_err == "not_found":
            return [], False
        if chain_err in ("symlink_rejected", "path_escapes_root"):
            diagnostics["symlinkRejections"].append(rel_path)
        else:
            diagnostics["errors"].append(f"{rel_path}:{chain_err}")
        return [], False

    stat_sig = file_stat_sig(handoffs_path)
    cache_key = f"handoffs:{os.path.realpath(str(handoffs_path))}"
    if stat_sig is not None:
        cached = cache_get(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig)
        if isinstance(cached, list):
            return cached, True

    fd, _fst, err = _safe_open_regular_fd(handoffs_path, root_real)
    if err or fd is None:
        if err in ("symlink_rejected", "path_escapes_root"):
            diagnostics["symlinkRejections"].append(rel_path)
        elif err == "secret_path_blocked":
            diagnostics["secretPathRejections"].append(rel_path)
        elif err != "not_found":
            diagnostics["errors"].append(f"{rel_path}:{err}")
        return [], False

    records: List[Dict[str, Any]] = []
    malformed_count = 0
    truncated = False
    total_bytes = 0

    try:
        with os.fdopen(fd, "rb") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                if lineno > MAX_HANDOFF_LINES:
                    truncated = True
                    diagnostics["warnings"].append("handoffs_line_limit_reached")
                    break
                total_bytes += len(raw_line)
                if total_bytes > MAX_HANDOFF_TOTAL_BYTES:
                    truncated = True
                    diagnostics["warnings"].append("handoffs_byte_limit_reached")
                    break
                stripped = raw_line.strip()
                if not stripped:
                    continue
                if len(stripped) > MAX_HANDOFF_LINE_BYTES:
                    malformed_count += 1
                    if len(diagnostics["malformedDetails"]) < 50:
                        diagnostics["malformedDetails"].append({"line": lineno, "error": "line_too_large"})
                    continue
                if b"\x00" in stripped:
                    malformed_count += 1
                    if len(diagnostics["malformedDetails"]) < 50:
                        diagnostics["malformedDetails"].append({"line": lineno, "error": "binary_line"})
                    continue
                try:
                    obj = json.loads(stripped.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    malformed_count += 1
                    if len(diagnostics["malformedDetails"]) < 50:
                        diagnostics["malformedDetails"].append({"line": lineno, "error": "invalid_json"})
                    continue
                if not isinstance(obj, dict):
                    malformed_count += 1
                    if len(diagnostics["malformedDetails"]) < 50:
                        diagnostics["malformedDetails"].append({"line": lineno, "error": "expected_json_object"})
                    continue

                schema_ver = obj.get("schemaVersion")
                if isinstance(schema_ver, bool) or schema_ver != ARTIFACT_SCHEMA_VERSION:
                    malformed_count += 1
                    if len(diagnostics["malformedDetails"]) < 50:
                        diagnostics["malformedDetails"].append({"line": lineno, "error": "unsupported_schema_version"})
                    continue
                task_id = str(obj.get("taskId") or "").strip()
                if not task_id:
                    malformed_count += 1
                    if len(diagnostics["malformedDetails"]) < 50:
                        diagnostics["malformedDetails"].append({"line": lineno, "error": "missing_task_id"})
                    continue

                status_raw = str(obj.get("status") or "").strip()
                if status_raw and status_raw not in VALID_HANDOFF_STATUSES:
                    diagnostics["warnings"].append(f"handoff_line_{lineno}:unknown_status:{status_raw[:32]}")

                ts_str = str(obj.get("ts") or "")
                records.append({
                    "lineNumber": lineno,
                    "schemaVersion": ARTIFACT_SCHEMA_VERSION,
                    "id": str(obj.get("id") or ""),
                    "ts": ts_str,
                    "tsEpoch": parse_iso_timestamp(ts_str) or 0.0,
                    "taskId": task_id,
                    "agent": str(obj.get("agent") or ""),
                    "sessionId": str(obj.get("sessionId") or ""),
                    "repoCommonDir": scrub_sensitive_text(str(obj.get("repoCommonDir") or ""))[:512],
                    "worktree": scrub_sensitive_text(str(obj.get("worktree") or ""))[:512],
                    "branch": scrub_sensitive_text(str(obj.get("branch") or ""))[:160],
                    "baseSha": str(obj.get("baseSha") or "")[:64],
                    "headSha": str(obj.get("headSha") or "")[:64],
                    "status": status_raw,
                    "summary": scrub_sensitive_text(str(obj.get("summary") or ""))[:2000],
                    "deliverables": [
                        scrub_sensitive_text(str(x))[:512]
                        for x in (obj.get("deliverables") or ())
                        if isinstance(x, str) and x.strip()
                    ][:64],
                    "evidenceRefs": [
                        scrub_sensitive_text(str(x))[:512]
                        for x in (obj.get("evidenceRefs") or ())
                        if isinstance(x, str) and x.strip()
                    ][:64],
                    "nextOwner": str(obj.get("nextOwner") or ""),
                    "nextSteps": [
                        scrub_sensitive_text(str(x))[:400]
                        for x in (obj.get("nextSteps") or ())
                        if isinstance(x, str) and x.strip()
                    ][:32],
                    "openQuestions": [
                        scrub_sensitive_text(str(x))[:400]
                        for x in (obj.get("openQuestions") or ())
                        if isinstance(x, str) and x.strip()
                    ][:32],
                })
    except OSError as exc:
        diagnostics["errors"].append(f"{rel_path}:os_error:{type(exc).__name__}")
        return records, True

    diagnostics["malformedLines"] += malformed_count
    diagnostics["handoffsTruncated"] = truncated
    # NEVER cache partial/malformed/truncated handoffs!
    if malformed_count == 0 and not truncated and stat_sig is not None:
        cache_put(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig, records)
    return records, True


def _parse_evidence_tree(
    evidence_dir: pathlib.Path,
    root_real: pathlib.Path,
    *,
    home_dir: pathlib.Path,
    diagnostics: Dict[str, Any],
) -> List[Dict[str, Any]]:
    rel_root = f"{ARTIFACT_DIR_NAME}/evidence"
    ok_chain, chain_err = _check_no_symlink_chain(evidence_dir, root_real)
    if not ok_chain:
        if chain_err in ("symlink_rejected", "path_escapes_root"):
            diagnostics["symlinkRejections"].append(rel_root)
        return []
    try:
        if not stat.S_ISDIR(os.lstat(str(evidence_dir)).st_mode):
            return []
    except OSError:
        return []

    records: List[Dict[str, Any]] = []
    try:
        task_dirs = sorted(evidence_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        diagnostics["errors"].append(f"{rel_root}:os_error:{type(exc).__name__}")
        return []

    for tdir in task_dirs:
        tid = tdir.name
        t_rel = f"{rel_root}/{tid}"
        try:
            tlst = os.lstat(str(tdir))
        except OSError:
            continue
        if stat.S_ISLNK(tlst.st_mode):
            diagnostics["symlinkRejections"].append(t_rel)
            continue
        if not stat.S_ISDIR(tlst.st_mode):
            continue
        if not TASK_ID_RE.fullmatch(tid):
            diagnostics["warnings"].append(f"invalid_evidence_task_dir:{tid[:40]}")
            continue

        try:
            ev_files = sorted(
                (p for p in tdir.iterdir() if p.name.endswith(".json")),
                key=lambda p: p.name,
            )
        except OSError as exc:
            diagnostics["errors"].append(f"{t_rel}:os_error:{type(exc).__name__}")
            continue

        for ev_path in ev_files[:MAX_EVIDENCE_FILES_PER_TASK]:
            ev_rel = f"{t_rel}/{ev_path.name}"
            if _is_secret_or_blocked_path(ev_path):
                diagnostics["secretPathRejections"].append(ev_rel)
                continue
            ok_ev, ev_chain_err = _check_no_symlink_chain(ev_path, root_real)
            if not ok_ev:
                if ev_chain_err in ("symlink_rejected", "path_escapes_root"):
                    diagnostics["symlinkRejections"].append(ev_rel)
                else:
                    diagnostics["errors"].append(f"{ev_rel}:{ev_chain_err}")
                continue

            stat_sig = file_stat_sig(ev_path)
            cache_key = f"evidence:{os.path.realpath(str(ev_path))}"
            if stat_sig is not None:
                cached = cache_get(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig)
                if isinstance(cached, dict) and cached.get("integrityValid") is True:
                    records.append(cached)
                    continue

            raw, _fst, err = _safe_read_regular_bytes(ev_path, root_real, max_bytes=MAX_ARTIFACT_FILE_BYTES)
            if err or raw is None:
                if err in ("symlink_rejected", "path_escapes_root"):
                    diagnostics["symlinkRejections"].append(ev_rel)
                elif err == "secret_path_blocked":
                    diagnostics["secretPathRejections"].append(ev_rel)
                else:
                    diagnostics["errors"].append(f"{ev_rel}:{err}")
                    diagnostics["malformedEvidence"].append({"relPath": ev_rel, "path": str(ev_path), "error": err})
                continue

            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                diagnostics["errors"].append(f"{ev_rel}:invalid_json")
                diagnostics["malformedEvidence"].append({"relPath": ev_rel, "path": str(ev_path), "error": "invalid_json"})
                continue
            if not isinstance(parsed, dict):
                diagnostics["errors"].append(f"{ev_rel}:expected_json_object")
                diagnostics["malformedEvidence"].append({"relPath": ev_rel, "path": str(ev_path), "error": "expected_json_object"})
                continue

            verified = verify_evidence_record(
                parsed,
                rel_path=ev_rel,
                full_path=str(ev_path),
                expected_task_id=tid,
            )
            if verified["tampered"]:
                diagnostics["tamperedEvidenceCount"] += 1
            if not verified["producerValid"]:
                diagnostics["untrustedProducerCount"] += 1
            if verified["integrityValid"] and stat_sig is not None:
                # Cache ONLY verified, valid evidence records
                cache_put(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig, verified)
            records.append(verified)

    records.sort(key=lambda r: (float(r.get("tsEpoch") or 0.0), str(r.get("runId") or "")), reverse=True)
    return records


def _empty_diagnostics() -> Dict[str, Any]:
    return {
        "malformedLines": 0,
        "malformedDetails": [],
        "malformedEvidence": [],
        "handoffsTruncated": False,
        "symlinkRejections": [],
        "secretPathRejections": [],
        "tamperedEvidenceCount": 0,
        "untrustedProducerCount": 0,
        "errors": [],
        "warnings": [],
    }


def discover_workspace_artifacts(
    workspace_path: Union[str, os.PathLike[str]],
    *,
    home_dir: Optional[Union[str, os.PathLike[str]]] = None,
) -> Dict[str, Any]:
    """Strictly read-only parser for `<workspace>/.agent-artifacts/`."""
    eff_home = pathlib.Path(os.path.expanduser(os.fspath(home_dir))) if home_dir is not None else pathlib.Path.home()
    ws_path = pathlib.Path(os.path.expanduser(os.fspath(workspace_path)))
    diagnostics = _empty_diagnostics()

    if not ws_path.is_dir():
        return {
            "ok": False,
            "error": "workspace_not_found",
            "present": False,
            "workspacePath": str(ws_path),
            "artifactDir": str(ws_path / ARTIFACT_DIR_NAME),
            "isGitRepo": False,
            "repoCommonDir": "",
            "manifest": None,
            "tasks": [],
            "handoffs": [],
            "handoffsPresent": False,
            "handoffsPath": "",
            "evidence": [],
            "diagnostics": diagnostics,
        }

    ws_real = pathlib.Path(os.path.realpath(str(ws_path)))
    common_dir, git_err = _resolve_repo_common_dir(str(ws_real))
    is_git = bool(common_dir and not git_err)
    repo_common_dir = common_dir if is_git else ""

    artifact_dir = ws_real / ARTIFACT_DIR_NAME
    try:
        st_art = os.lstat(str(artifact_dir))
    except FileNotFoundError:
        return {
            "ok": True,
            "present": False,
            "workspacePath": str(ws_real),
            "artifactDir": str(artifact_dir),
            "isGitRepo": is_git,
            "repoCommonDir": repo_common_dir,
            "manifest": None,
            "tasks": [],
            "handoffs": [],
            "handoffsPresent": False,
            "handoffsPath": "",
            "evidence": [],
            "diagnostics": diagnostics,
        }
    except OSError as exc:
        diagnostics["errors"].append(f"{ARTIFACT_DIR_NAME}:os_error:{type(exc).__name__}")
        return {
            "ok": False,
            "error": f"os_error:{type(exc).__name__}",
            "present": False,
            "workspacePath": str(ws_real),
            "artifactDir": str(artifact_dir),
            "isGitRepo": is_git,
            "repoCommonDir": repo_common_dir,
            "manifest": None,
            "tasks": [],
            "handoffs": [],
            "handoffsPresent": False,
            "handoffsPath": "",
            "evidence": [],
            "diagnostics": diagnostics,
        }

    if stat.S_ISLNK(st_art.st_mode) or not stat.S_ISDIR(st_art.st_mode):
        diagnostics["symlinkRejections"].append(ARTIFACT_DIR_NAME)
        diagnostics["errors"].append(f"{ARTIFACT_DIR_NAME}:symlink_rejected")
        return {
            "ok": True,
            "present": False,
            "workspacePath": str(ws_real),
            "artifactDir": str(artifact_dir),
            "isGitRepo": is_git,
            "repoCommonDir": repo_common_dir,
            "manifest": None,
            "tasks": [],
            "handoffs": [],
            "handoffsPresent": False,
            "handoffsPath": "",
            "evidence": [],
            "diagnostics": diagnostics,
        }

    manifest = _parse_manifest(artifact_dir / "manifest.json", ws_real, home_dir=eff_home, diagnostics=diagnostics)
    active_task_id = str(manifest.get("activeTaskId") or "") if isinstance(manifest, dict) else ""

    handoffs_path = artifact_dir / "handoffs.jsonl"
    handoffs, handoffs_present = _parse_handoffs_jsonl(
        handoffs_path,
        ws_real,
        home_dir=eff_home,
        diagnostics=diagnostics,
    )

    evidence = _parse_evidence_tree(
        artifact_dir / "evidence",
        ws_real,
        home_dir=eff_home,
        diagnostics=diagnostics,
    )

    # Discover task directories under `.agent-artifacts/tasks/<task_id>/`
    tasks_by_id: Dict[str, Dict[str, Any]] = {}
    tasks_dir = artifact_dir / "tasks"
    ok_tasks_dir, tasks_err = _check_no_symlink_chain(tasks_dir, ws_real)
    if ok_tasks_dir:
        try:
            if stat.S_ISDIR(os.lstat(str(tasks_dir)).st_mode):
                for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name):
                    tid = entry.name
                    t_rel = f"{ARTIFACT_DIR_NAME}/tasks/{tid}"
                    try:
                        tlst = os.lstat(str(entry))
                    except OSError:
                        continue
                    if stat.S_ISLNK(tlst.st_mode):
                        diagnostics["symlinkRejections"].append(t_rel)
                        continue
                    if not stat.S_ISDIR(tlst.st_mode):
                        continue
                    if not TASK_ID_RE.fullmatch(tid):
                        diagnostics["warnings"].append(f"invalid_task_dir:{tid[:40]}")
                        continue
                    spec_info = _read_markdown_summary(
                        entry / "spec.md",
                        ws_real,
                        rel_path=f"{t_rel}/spec.md",
                        home_dir=eff_home,
                        diagnostics=diagnostics,
                    )
                    plan_info = _read_markdown_summary(
                        entry / "plan.md",
                        ws_real,
                        rel_path=f"{t_rel}/plan.md",
                        home_dir=eff_home,
                        diagnostics=diagnostics,
                    )
                    deliverables = _inventory_deliverables(
                        entry / "deliverables",
                        ws_real,
                        task_id=tid,
                        diagnostics=diagnostics,
                    )
                    tasks_by_id[tid] = {
                        "taskId": tid,
                        "hasTaskDir": True,
                        "isActive": bool(active_task_id and active_task_id == tid),
                        "spec": spec_info,
                        "plan": plan_info,
                        "deliverables": deliverables,
                        "deliverableCount": len(deliverables),
                        "handoffCount": 0,
                        "latestHandoff": None,
                        "evidenceCount": 0,
                        "verifiedEvidenceCount": 0,
                        "verifiedPassedCount": 0,
                        "tamperedEvidenceCount": 0,
                        "latestEvidence": None,
                    }
        except OSError as exc:
            diagnostics["errors"].append(f"{ARTIFACT_DIR_NAME}/tasks:os_error:{type(exc).__name__}")
    elif tasks_err in ("symlink_rejected", "path_escapes_root"):
        diagnostics["symlinkRejections"].append(f"{ARTIFACT_DIR_NAME}/tasks")

    # Attach handoffs and evidence counts to tasks (including tasks referenced only in handoffs/evidence)
    def _ensure_task_slot(tid: str) -> Optional[Dict[str, Any]]:
        if not tid or not TASK_ID_RE.fullmatch(tid):
            return None
        slot = tasks_by_id.get(tid)
        if slot is None:
            t_rel = f"{ARTIFACT_DIR_NAME}/tasks/{tid}"
            slot = {
                "taskId": tid,
                "hasTaskDir": False,
                "isActive": bool(active_task_id and active_task_id == tid),
                "spec": {"exists": False, "relPath": f"{t_rel}/spec.md", "path": str(ws_real / t_rel / "spec.md"), "title": "", "headings": [], "excerpt": "", "lineCount": 0, "sizeBytes": 0, "updatedAt": "", "updatedTs": 0.0, "sha256": "", "error": ""},
                "plan": {"exists": False, "relPath": f"{t_rel}/plan.md", "path": str(ws_real / t_rel / "plan.md"), "title": "", "headings": [], "excerpt": "", "lineCount": 0, "sizeBytes": 0, "updatedAt": "", "updatedTs": 0.0, "sha256": "", "error": ""},
                "deliverables": [],
                "deliverableCount": 0,
                "handoffCount": 0,
                "latestHandoff": None,
                "evidenceCount": 0,
                "verifiedEvidenceCount": 0,
                "verifiedPassedCount": 0,
                "tamperedEvidenceCount": 0,
                "latestEvidence": None,
            }
            tasks_by_id[tid] = slot
        return slot

    for ho in handoffs:
        slot = _ensure_task_slot(str(ho.get("taskId") or ""))
        if slot is None:
            continue
        slot["handoffCount"] += 1
        prev = slot["latestHandoff"]
        if prev is None or float(ho.get("tsEpoch") or 0.0) >= float(prev.get("tsEpoch") or 0.0):
            slot["latestHandoff"] = ho

    for ev in evidence:
        slot = _ensure_task_slot(str(ev.get("taskId") or ""))
        if slot is None:
            continue
        slot["evidenceCount"] += 1
        if ev.get("integrityValid"):
            slot["verifiedEvidenceCount"] += 1
            if ev.get("passed"):
                slot["verifiedPassedCount"] += 1
        if ev.get("tampered") or not ev.get("producerValid"):
            slot["tamperedEvidenceCount"] += 1
        prev_ev = slot["latestEvidence"]
        if prev_ev is None or float(ev.get("tsEpoch") or 0.0) >= float(prev_ev.get("tsEpoch") or 0.0):
            slot["latestEvidence"] = ev

    tasks_list = sorted(
        tasks_by_id.values(),
        key=lambda t: (0 if t["isActive"] else 1, t["taskId"]),
    )

    return {
        "ok": True,
        "present": True,
        "workspacePath": str(ws_real),
        "artifactDir": str(artifact_dir),
        "isGitRepo": is_git,
        "repoCommonDir": repo_common_dir,
        "manifest": manifest,
        "tasks": tasks_list,
        "handoffs": handoffs,
        "handoffsPresent": handoffs_present,
        "handoffsPath": str(handoffs_path) if handoffs_present else "",
        "evidence": evidence,
        "diagnostics": diagnostics,
    }


def _extract_paths_from_session_field(raw_val: Any) -> List[str]:
    out: List[str] = []
    if not raw_val:
        return out
    if isinstance(raw_val, (list, tuple, set)):
        for item in raw_val:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, Mapping):
                for key in ("fullPath", "path", "filePath", "relPath", "displayPath"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        out.append(val.strip())
                        break
    return out


def _extract_session_texts(raw_sess: Mapping[str, Any]) -> List[str]:
    texts: List[str] = []
    for key in ("title", "prompt", "userPrompt", "fullPrompt", "summary"):
        val = raw_sess.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    meta = raw_sess.get("metadata")
    if isinstance(meta, Mapping):
        for key in ("taskId", "goalCode", "prompt", "title", "tags"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                texts.append(val)
            elif isinstance(val, list):
                texts.extend(str(x) for x in val if isinstance(x, str) and x.strip())
    for list_key in ("userTurns", "turns", "prompts"):
        seq = raw_sess.get(list_key)
        if isinstance(seq, list):
            for entry in seq[:64]:
                if isinstance(entry, str) and entry.strip():
                    texts.append(entry)
                elif isinstance(entry, Mapping):
                    for tk in ("text", "userPrompt", "fullPrompt", "prompt"):
                        tv = entry.get(tk)
                        if isinstance(tv, str) and tv.strip():
                            texts.append(tv)
    return texts


def _normalize_session_record(raw_sess: Mapping[str, Any]) -> Dict[str, Any]:
    provider = _norm_provider(
        raw_sess.get("provider")
        or raw_sess.get("sourceApp")
        or raw_sess.get("agent")
        or raw_sess.get("app")
        or ""
    )
    raw_id = str(raw_sess.get("sessionId") or raw_sess.get("id") or "").strip()
    canon_id = str(raw_sess.get("rawSessionId") or _canonical_sid(provider, raw_id)).strip()
    disp_id = _display_sid(provider, raw_id or canon_id) if (raw_id or canon_id) else ""

    cwd = str(
        raw_sess.get("cwd")
        or raw_sess.get("workspacePath")
        or raw_sess.get("worktree")
        or raw_sess.get("worktreePath")
        or ""
    ).strip()
    git_branch = str(raw_sess.get("gitBranch") or raw_sess.get("branch") or "").strip()
    head_sha = str(raw_sess.get("headSha") or raw_sess.get("commitSha") or raw_sess.get("gitSha") or "").strip()
    repo_common_dir = str(raw_sess.get("repoCommonDir") or "").strip()

    first_ts = parse_iso_timestamp(raw_sess.get("firstTs") or raw_sess.get("startedAt") or raw_sess.get("createdAt")) or 0.0
    last_ts = parse_iso_timestamp(
        raw_sess.get("lastTs")
        or raw_sess.get("updatedAt")
        or raw_sess.get("lastModifiedIso")
        or raw_sess.get("lastModified")
    ) or 0.0
    if first_ts <= 0.0 and last_ts > 0.0:
        first_ts = last_ts
    if last_ts <= 0.0 and first_ts > 0.0:
        last_ts = first_ts

    touched_paths: List[str] = []
    for fkey in ("files_read", "filesRead", "readPaths", "files_modified", "filesModified", "editedPaths", "editedFiles", "artifacts"):
        touched_paths.extend(_extract_paths_from_session_field(raw_sess.get(fkey)))
    # Also gather per-turn file touches if present
    for t_entry in (raw_sess.get("turns") or ())[:64]:
        if isinstance(t_entry, Mapping):
            for tk in ("filesRead", "filesModified", "artifactsTouched"):
                touched_paths.extend(_extract_paths_from_session_field(t_entry.get(tk)))

    texts = _extract_session_texts(raw_sess)
    explicit_task_tags: List[str] = []
    explicit_goal_tags: List[str] = []
    for txt in texts:
        for m_t in TASK_TAG_RE.findall(txt):
            tl = m_t.lower()
            if tl not in explicit_task_tags:
                explicit_task_tags.append(tl)
        for m_g in GOAL_TAG_RE.findall(txt):
            gl = m_g.lower()
            if gl not in explicit_goal_tags:
                explicit_goal_tags.append(gl)
    if isinstance(raw_sess.get("taskId"), str) and TASK_ID_RE.fullmatch(raw_sess["taskId"].strip()):
        et = raw_sess["taskId"].strip().lower()
        if et not in explicit_task_tags:
            explicit_task_tags.append(et)

    return {
        "provider": provider,
        "sessionId": disp_id or raw_id,
        "rawSessionId": canon_id or raw_id,
        "title": scrub_sensitive_text(str(raw_sess.get("title") or disp_id or raw_id))[:140],
        "cwd": cwd,
        "gitBranch": git_branch,
        "headSha": head_sha,
        "repoCommonDir": repo_common_dir,
        "firstTs": first_ts,
        "lastTs": last_ts,
        "touchedPaths": list(dict.fromkeys(touched_paths)),
        "taskTags": explicit_task_tags,
        "goalTags": explicit_goal_tags,
    }


def _norm_path_soft(raw_path: str) -> str:
    s = str(raw_path or "").strip()
    if not s:
        return ""
    try:
        expanded = os.path.expanduser(s)
        if os.path.exists(expanded):
            return os.path.realpath(expanded).rstrip(os.sep)
        return os.path.normpath(expanded).rstrip(os.sep)
    except OSError:
        return s.rstrip(os.sep)


def _extract_artifact_rel_path(
    raw_path: str,
    *,
    ws_real_str: str,
    repo_common_dir: str,
    cwd_norm: str,
    repo_dir_cache: Dict[str, str],
) -> Optional[str]:
    """Return path relative to `.agent-artifacts/` if `raw_path` touches this workspace's artifact dir."""
    s = str(raw_path or "").strip().replace("\\", "/")
    if not s:
        return None
    marker = f"/{ARTIFACT_DIR_NAME}/"
    if not os.path.isabs(s):
        cleaned = s.lstrip("./")
        if cleaned == ARTIFACT_DIR_NAME:
            return ""
        if cleaned.startswith(f"{ARTIFACT_DIR_NAME}/"):
            # Relative path belongs to this workspace if cwd matches workspace/repo or cwd wasn't provided
            if not cwd_norm or _is_within_root(cwd_norm, ws_real_str):
                return cleaned[len(ARTIFACT_DIR_NAME) + 1 :]
            if repo_common_dir:
                c_common = _memo_resolve_common_dir(cwd_norm, repo_dir_cache)
                if c_common and c_common == repo_common_dir:
                    return cleaned[len(ARTIFACT_DIR_NAME) + 1 :]
        return None

    norm_p = _norm_path_soft(s)
    art_root = os.path.join(ws_real_str, ARTIFACT_DIR_NAME)
    if norm_p == art_root:
        return ""
    if norm_p.startswith(art_root + os.sep):
        return norm_p[len(art_root) + 1 :].replace("\\", "/")

    # Also match sibling git worktree `.agent-artifacts/` sharing exact repoCommonDir
    if repo_common_dir and marker in norm_p.replace("\\", "/"):
        posix_p = norm_p.replace("\\", "/")
        prefix, rel_after = posix_p.split(marker, 1)
        if prefix:
            p_common = _memo_resolve_common_dir(prefix, repo_dir_cache)
            if p_common and p_common == repo_common_dir:
                return rel_after
    return None


def _memo_resolve_common_dir(path_str: str, cache: Dict[str, str]) -> str:
    if not path_str:
        return ""
    if path_str in cache:
        return cache[path_str]
    if not os.path.isdir(path_str):
        cache[path_str] = ""
        return ""
    common_dir, err = _resolve_repo_common_dir(path_str)
    val = common_dir if (common_dir and not err) else ""
    cache[path_str] = val
    return val


def _shas_match(sha_a: str, sha_b: str) -> bool:
    a = str(sha_a or "").strip().lower()
    b = str(sha_b or "").strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def _compute_workspace_activity_window(discovery: Mapping[str, Any]) -> Tuple[float, float]:
    ts_values: List[float] = []
    manifest = discovery.get("manifest")
    if isinstance(manifest, Mapping):
        for k in ("createdAt", "updatedAt"):
            tv = parse_iso_timestamp(manifest.get(k))
            if tv and tv > 0:
                ts_values.append(tv)
    for ho in discovery.get("handoffs") or ():
        tv = float(ho.get("tsEpoch") or 0.0)
        if tv > 0:
            ts_values.append(tv)
    for ev in discovery.get("evidence") or ():
        tv = float(ev.get("tsEpoch") or 0.0)
        if tv > 0:
            ts_values.append(tv)
    for task in discovery.get("tasks") or ():
        for k in ("spec", "plan"):
            doc = task.get(k)
            if isinstance(doc, Mapping) and float(doc.get("updatedTs") or 0.0) > 0:
                ts_values.append(float(doc["updatedTs"]))
    if not ts_values:
        return 0.0, 0.0
    return min(ts_values), max(ts_values)


def correlate_workspace_artifacts(
    workspace_path: Union[str, os.PathLike[str]],
    sessions: Sequence[Mapping[str, Any]],
    *,
    discovery: Optional[Mapping[str, Any]] = None,
    home_dir: Optional[Union[str, os.PathLike[str]]] = None,
) -> Dict[str, Any]:
    """Correlate discovered `.agent-artifacts/` tasks & handoffs with 4-CLI sessions using strict layered provenance.

    Layers:
      - `linked`: explicit `sessionId` match in `handoffs.jsonl`, or `[task:<task_id>]` / `[goal:<code>]` anchor.
      - `observed`: session touched `.agent-artifacts/tasks/<task_id>/...`, `handoffs.jsonl`, `manifest.json`,
        or referenced evidence, OR exact `(worktree, branch/headSha)` match within handoff time window.
      - `candidate`: same git `repoCommonDir` (or non-git `workspaceRoot`) + overlapping activity time window.
        Strictly quarantined from linked/observed/attributed totals.
    """
    disc = dict(discovery) if discovery is not None else discover_workspace_artifacts(workspace_path, home_dir=home_dir)
    ws_real_str = str(disc.get("workspacePath") or _norm_path_soft(os.fspath(workspace_path)))
    repo_common_dir = str(disc.get("repoCommonDir") or "")
    is_git = bool(disc.get("isGitRepo"))
    manifest = disc.get("manifest") if isinstance(disc.get("manifest"), Mapping) else {}
    active_task_id = str(manifest.get("activeTaskId") or "").strip().lower()
    handoffs = list(disc.get("handoffs") or ())
    tasks = list(disc.get("tasks") or ())
    known_task_ids = {str(t.get("taskId") or "").lower() for t in tasks if t.get("taskId")}
    if active_task_id:
        known_task_ids.add(active_task_id)

    # Index handoffs by normalized sessionId and collect referenced evidence/deliverable paths
    handoffs_by_sid: Dict[str, List[Mapping[str, Any]]] = {}
    evidence_ref_to_tasks: Dict[str, Set[str]] = {}
    for ho in handoffs:
        tid = str(ho.get("taskId") or "").strip().lower()
        raw_hsid = str(ho.get("sessionId") or "").strip()
        if raw_hsid:
            handoffs_by_sid.setdefault(raw_hsid.lower(), []).append(ho)
            h_prov = _norm_provider(ho.get("agent") or "")
            canon_hsid = _canonical_sid(h_prov, raw_hsid).lower()
            if canon_hsid:
                handoffs_by_sid.setdefault(canon_hsid, []).append(ho)
        for eref in ho.get("evidenceRefs") or ():
            norm_ref = str(eref).strip().replace("\\", "/").lstrip("./")
            if norm_ref and tid:
                evidence_ref_to_tasks.setdefault(norm_ref, set()).add(tid)
                if norm_ref.startswith(f"{ARTIFACT_DIR_NAME}/"):
                    evidence_ref_to_tasks.setdefault(norm_ref[len(ARTIFACT_DIR_NAME) + 1 :], set()).add(tid)

    ws_min_ts, ws_max_ts = _compute_workspace_activity_window(disc)
    repo_dir_cache: Dict[str, str] = {ws_real_str: repo_common_dir} if ws_real_str else {}

    linked_list: List[Dict[str, Any]] = []
    observed_list: List[Dict[str, Any]] = []
    candidate_list: List[Dict[str, Any]] = []
    by_task: Dict[str, Dict[str, Any]] = {
        tid: {"linked": [], "observed": [], "candidates": [], "linkedCount": 0, "observedCount": 0, "confirmedCount": 0, "candidateCount": 0}
        for tid in sorted(known_task_ids)
    }

    def _ensure_by_task(tid: str) -> Dict[str, Any]:
        key = tid.lower()
        if key not in by_task:
            by_task[key] = {
                "linked": [],
                "observed": [],
                "candidates": [],
                "linkedCount": 0,
                "observedCount": 0,
                "confirmedCount": 0,
                "candidateCount": 0,
            }
        return by_task[key]

    seen_sessions: Set[Tuple[str, str]] = set()

    for raw_sess in sessions:
        if not isinstance(raw_sess, Mapping):
            continue
        sess = _normalize_session_record(raw_sess)
        sid = sess["sessionId"]
        raw_sid = sess["rawSessionId"]
        prov = sess["provider"]
        if not sid and not raw_sid:
            continue
        dedup_k = (prov, (raw_sid or sid).lower())
        if dedup_k in seen_sessions:
            continue
        seen_sessions.add(dedup_k)

        cwd_norm = _norm_path_soft(sess["cwd"])
        first_ts = float(sess["firstTs"] or 0.0)
        last_ts = float(sess["lastTs"] or first_ts)

        level = ""
        reasons: List[str] = []
        matched_tasks: Set[str] = set()
        matched_handoff_ids: List[str] = []
        matched_paths: List[str] = []

        # --- Layer 1: LINKED ---
        # 1a. Explicit sessionId match in handoffs.jsonl
        ho_hits: List[Mapping[str, Any]] = []
        for cand_sid in (sid.lower(), raw_sid.lower()):
            if cand_sid and cand_sid in handoffs_by_sid:
                for ho in handoffs_by_sid[cand_sid]:
                    if ho not in ho_hits:
                        ho_hits.append(ho)
        if ho_hits:
            level = "linked"
            for ho in ho_hits:
                tid = str(ho.get("taskId") or "").strip().lower()
                if tid:
                    matched_tasks.add(tid)
                hid = str(ho.get("id") or "")
                if hid and hid not in matched_handoff_ids:
                    matched_handoff_ids.append(hid)
            reasons.append(f"Explicit sessionId match in handoffs.jsonl ({len(ho_hits)} entry/entries)")

        # 1b. Explicit [task:<task_id>] or [goal:<code>] tag in session metadata/prompt
        if sess["taskTags"]:
            # If workspace has discovered tasks, prioritize matching known tasks; still link explicit tags
            matching_known = [t for t in sess["taskTags"] if not known_task_ids or t in known_task_ids]
            if matching_known:
                level = "linked"
                matched_tasks.update(matching_known)
                reasons.append("Explicit [task:...] anchor: " + ", ".join(f"[task:{t}]" for t in matching_known))
        if sess["goalTags"]:
            # A [goal:<code>] anchor counts as linked when session is in this workspace/repo or touches artifacts
            in_same_repo = False
            if cwd_norm:
                if _is_within_root(cwd_norm, ws_real_str):
                    in_same_repo = True
                elif repo_common_dir:
                    s_common = sess["repoCommonDir"] or _memo_resolve_common_dir(cwd_norm, repo_dir_cache)
                    in_same_repo = bool(s_common and _norm_path_soft(s_common) == _norm_path_soft(repo_common_dir))
            if in_same_repo or not cwd_norm or level == "linked":
                level = "linked"
                reasons.append("Explicit [goal:...] anchor: " + ", ".join(f"[goal:{g}]" for g in sess["goalTags"]))

        # --- Layer 2: OBSERVED ---
        # Always collect observed artifact file touches & worktree/branch matches (also enriches linked records)
        obs_reasons: List[str] = []
        for tp in sess["touchedPaths"]:
            art_rel = _extract_artifact_rel_path(
                tp,
                ws_real_str=ws_real_str,
                repo_common_dir=repo_common_dir,
                cwd_norm=cwd_norm,
                repo_dir_cache=repo_dir_cache,
            )
            if art_rel is None:
                # Check if raw relative path directly matches a handoff evidenceRef
                norm_tp = tp.strip().replace("\\", "/").lstrip("./")
                if norm_tp in evidence_ref_to_tasks:
                    matched_paths.append(norm_tp)
                    matched_tasks.update(evidence_ref_to_tasks[norm_tp])
                    obs_reasons.append(f"Touched referenced evidence ({norm_tp})")
                continue

            full_rel = f"{ARTIFACT_DIR_NAME}/{art_rel}" if art_rel else ARTIFACT_DIR_NAME
            if full_rel not in matched_paths:
                matched_paths.append(full_rel)
            parts = art_rel.split("/") if art_rel else []
            if len(parts) >= 2 and parts[0] in ("tasks", "evidence") and TASK_ID_RE.fullmatch(parts[1]):
                tid = parts[1].lower()
                matched_tasks.add(tid)
                obs_reasons.append(f"Touched {full_rel}")
            elif art_rel == "handoffs.jsonl":
                obs_reasons.append("Touched .agent-artifacts/handoffs.jsonl")
                if active_task_id and not matched_tasks:
                    matched_tasks.add(active_task_id)
            elif art_rel == "manifest.json":
                obs_reasons.append("Touched .agent-artifacts/manifest.json")
            elif art_rel in evidence_ref_to_tasks:
                matched_tasks.update(evidence_ref_to_tasks[art_rel])
                obs_reasons.append(f"Touched referenced evidence ({full_rel})")

        # 2b. Exact (worktree, branch/headSha) match within handoff time window
        if cwd_norm and (sess["gitBranch"] or sess["headSha"]) and first_ts > 0.0:
            for ho in handoffs:
                h_ts = float(ho.get("tsEpoch") or 0.0)
                if h_ts <= 0.0:
                    continue
                if last_ts < (h_ts - HANDOFF_TIME_WINDOW_SEC) or first_ts > (h_ts + HANDOFF_TIME_WINDOW_SEC):
                    continue
                h_wt_raw = str(ho.get("worktree") or "").strip()
                h_wt_norm = ws_real_str if (not h_wt_raw or h_wt_raw == ".") else _norm_path_soft(h_wt_raw)
                if not h_wt_norm or not _is_within_root(cwd_norm, h_wt_norm):
                    continue
                br_match = bool(sess["gitBranch"] and ho.get("branch") and sess["gitBranch"] == str(ho.get("branch")))
                sha_match = _shas_match(sess["headSha"], str(ho.get("headSha") or "")) or _shas_match(
                    sess["headSha"], str(ho.get("baseSha") or "")
                )
                if br_match or sha_match:
                    tid = str(ho.get("taskId") or "").strip().lower()
                    if tid:
                        matched_tasks.add(tid)
                    hid = str(ho.get("id") or "")
                    if hid and hid not in matched_handoff_ids:
                        matched_handoff_ids.append(hid)
                    match_kind = "branch" if br_match else "headSha"
                    obs_reasons.append(f"Exact worktree + {match_kind} match within handoff window")

        if not level and obs_reasons:
            level = "observed"
        if obs_reasons:
            for r in obs_reasons:
                if r not in reasons:
                    reasons.append(r)

        # --- Layer 3: CANDIDATE (strictly quarantined!) ---
        if not level:
            repo_match = False
            if is_git and repo_common_dir:
                s_common = sess["repoCommonDir"]
                if s_common:
                    repo_match = _norm_path_soft(s_common) == _norm_path_soft(repo_common_dir)
                elif cwd_norm:
                    if _is_within_root(cwd_norm, ws_real_str):
                        repo_match = True
                    else:
                        resolved_c = _memo_resolve_common_dir(cwd_norm, repo_dir_cache)
                        repo_match = bool(resolved_c and _norm_path_soft(resolved_c) == _norm_path_soft(repo_common_dir))
            elif cwd_norm:
                repo_match = _is_within_root(cwd_norm, ws_real_str)

            if repo_match:
                time_ok = True
                if ws_min_ts > 0.0 and ws_max_ts > 0.0 and first_ts > 0.0 and last_ts > 0.0:
                    time_ok = (last_ts >= (ws_min_ts - CANDIDATE_PRE_WINDOW_SEC)) and (
                        first_ts <= (ws_max_ts + CANDIDATE_POST_WINDOW_SEC)
                    )
                if time_ok:
                    level = "candidate"
                    if is_git:
                        reasons.append("Same git repoCommonDir within artifact activity window (unanchored candidate)")
                    else:
                        reasons.append("Same non-git workspaceRoot within artifact activity window (unanchored candidate)")
                    if active_task_id:
                        matched_tasks.add(active_task_id)

        if not level:
            continue

        entry = {
            "level": level,
            "provider": prov,
            "sessionId": sid,
            "rawSessionId": raw_sid,
            "title": sess["title"],
            "cwd": scrub_sensitive_text(sess["cwd"])[:512] if sess["cwd"] else "",
            "gitBranch": sess["gitBranch"],
            "headSha": sess["headSha"],
            "taskIds": sorted(matched_tasks),
            "goalCodes": list(sess["goalTags"]),
            "handoffIds": matched_handoff_ids,
            "matchedPaths": matched_paths[:32],
            "reasons": reasons[:8],
            "firstTs": first_ts,
            "lastTs": last_ts,
            "updatedAt": ts_to_iso(last_ts) if last_ts > 0 else "",
        }

        if level == "linked":
            linked_list.append(entry)
            for tid in matched_tasks:
                slot = _ensure_by_task(tid)
                slot["linked"].append(entry)
        elif level == "observed":
            observed_list.append(entry)
            for tid in matched_tasks:
                slot = _ensure_by_task(tid)
                slot["observed"].append(entry)
        else:
            # Candidate is strictly quarantined — NEVER added to linked/observed/attributed totals!
            candidate_list.append(entry)
            for tid in matched_tasks:
                slot = _ensure_by_task(tid)
                slot["candidates"].append(entry)

    # Sort deterministically by recency desc, then sessionId
    for bucket in (linked_list, observed_list, candidate_list):
        bucket.sort(key=lambda e: (-float(e.get("lastTs") or 0.0), str(e.get("sessionId") or "")))

    for slot in by_task.values():
        slot["linked"].sort(key=lambda e: (-float(e.get("lastTs") or 0.0), str(e.get("sessionId") or "")))
        slot["observed"].sort(key=lambda e: (-float(e.get("lastTs") or 0.0), str(e.get("sessionId") or "")))
        slot["candidates"].sort(key=lambda e: (-float(e.get("lastTs") or 0.0), str(e.get("sessionId") or "")))
        slot["linkedCount"] = len(slot["linked"])
        slot["observedCount"] = len(slot["observed"])
        slot["confirmedCount"] = len(slot["linked"]) + len(slot["observed"])
        slot["candidateCount"] = len(slot["candidates"])

    by_provider: Dict[str, int] = {}
    for e in (*linked_list, *observed_list):
        p = str(e.get("provider") or "unknown")
        by_provider[p] = by_provider.get(p, 0) + 1

    cand_by_provider: Dict[str, int] = {}
    for e in candidate_list:
        p = str(e.get("provider") or "unknown")
        cand_by_provider[p] = cand_by_provider.get(p, 0) + 1

    return {
        "ok": True,
        "workspacePath": ws_real_str,
        "isGitRepo": is_git,
        "repoCommonDir": repo_common_dir,
        "linked": linked_list,
        "observed": observed_list,
        "candidates": candidate_list,
        "byTask": by_task,
        "summary": {
            "linkedCount": len(linked_list),
            "observedCount": len(observed_list),
            "attributedCount": len(linked_list) + len(observed_list),
            "candidateCount": len(candidate_list),
            "byProvider": by_provider,
            "candidateByProvider": cand_by_provider,
        },
    }


def _collect_native_sessions_readonly(
    home_dir: pathlib.Path,
    gemini_dir: Optional[pathlib.Path],
    *,
    priority_session_ids: Iterable[str] = (),
    max_sessions: int = 120,
) -> List[Dict[str, Any]]:
    """Strictly read-only collection of native 4-CLI session observations (zero DB writes)."""
    from .goals.attribution import _extract_file_observation
    from .session_archive import sources as archive_sources

    priority_set = {str(s).strip().lower() for s in priority_session_ids if str(s).strip()}
    for sid in list(priority_set):
        if ":" in sid:
            priority_set.add(sid.split(":", 1)[1])

    try:
        discovered = list(archive_sources(home_dir))
    except Exception:
        discovered = []

    # Sort newest first while prioritizing any sessionId explicitly referenced in handoffs/evidence
    def _is_priority(src: Any) -> bool:
        raw_id = str(getattr(src, "id", "") or "").strip()
        prov = _norm_provider(getattr(src, "app", ""))
        return raw_id.lower() in priority_set or _canonical_sid(prov, raw_id).lower() in priority_set

    def _sort_key(src: Any) -> Tuple[int, float]:
        is_prio = 0 if _is_priority(src) else 1
        upd = float(getattr(src, "updated", 0) or 0)
        return (is_prio, -upd)

    discovered.sort(key=_sort_key)

    sessions_out: List[Dict[str, Any]] = []
    seen_paths: Set[str] = set()

    for src in discovered:
        if getattr(src, "system", False):
            continue
        prov = _norm_provider(getattr(src, "app", ""))
        if prov not in ("antigravity", "claude", "codex", "pi"):
            continue
        if len(sessions_out) >= max_sessions and not _is_priority(src):
            continue
        inline = getattr(src, "inline", ())
        if inline:
            user_turns = [
                {"turn": idx + 1, "ts": float(getattr(src, "updated", 0) or 0), "text": scrub_sensitive_text(str(body))[:2000]}
                for idx, (role, body, _st) in enumerate(inline)
                if role == "user" and body
            ]
            sessions_out.append({
                "provider": prov,
                "sessionId": _display_sid(prov, src.id),
                "rawSessionId": _canonical_sid(prov, src.id),
                "title": scrub_sensitive_text(str(getattr(src, "title", "") or src.id))[:120],
                "cwd": "",
                "gitBranch": "",
                "headSha": "",
                "firstTs": float(getattr(src, "updated", 0) or 0),
                "lastTs": float(getattr(src, "updated", 0) or 0),
                "userTurns": user_turns[:16],
                "readPaths": [],
                "editedPaths": [],
            })
            continue

        src_path = getattr(src, "path", None)
        if not isinstance(src_path, pathlib.Path) or not src_path.is_file():
            continue
        real_p = os.path.realpath(str(src_path))
        if real_p in seen_paths:
            continue
        seen_paths.add(real_p)

        stat_sig = file_stat_sig(src_path)
        cache_key = f"sess:{prov}:{real_p}"
        payload = None
        if stat_sig is not None:
            cached = cache_get(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig)
            if isinstance(cached, dict) and cached.get("sessionId"):
                payload = cached
        if payload is None:
            payload = _extract_file_observation(prov, str(src.id), src_path, title_hint=str(getattr(src, "title", "") or ""))
            if stat_sig is not None and payload.get("sessionId"):
                cache_put(home_dir, _PARSE_CACHE_NAMESPACE, _PARSE_CACHE_VERSION, cache_key, stat_sig, payload)
        sessions_out.append(payload)

    # If a custom gemini_dir outside home_dir/.gemini was supplied, also inspect its Antigravity transcripts read-only
    if gemini_dir is not None:
        eff_gdir = pathlib.Path(gemini_dir).expanduser()
        default_gdir = home_dir / ".gemini"
        try:
            gdir_diff = os.path.realpath(str(eff_gdir)) != os.path.realpath(str(default_gdir))
        except OSError:
            gdir_diff = True
        if gdir_diff and eff_gdir.is_dir():
            for sub in ("antigravity", "antigravity-cli", "antigravity-ide"):
                brain = eff_gdir / sub / "brain"
                if not brain.is_dir():
                    continue
                try:
                    convs = sorted(brain.iterdir(), key=lambda p: p.name)
                except OSError:
                    continue
                for cdir in convs:
                    if not cdir.is_dir() or cdir.is_symlink():
                        continue
                    tfile = cdir / ".system_generated" / "logs" / "transcript.jsonl"
                    if not tfile.is_file() or tfile.is_symlink():
                        continue
                    rp = os.path.realpath(str(tfile))
                    if rp in seen_paths:
                        continue
                    seen_paths.add(rp)
                    sessions_out.append(_extract_file_observation("antigravity", cdir.name, tfile))

    return sessions_out


def build_workspace_artifacts_snapshot(
    workspace_path: Union[str, os.PathLike[str]],
    *,
    home_dir: Optional[Union[str, os.PathLike[str]]] = None,
    gemini_dir: Optional[Union[str, os.PathLike[str]]] = None,
    sessions: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build complete strictly read-only JSON payload for API & CLI consumption."""
    eff_home = pathlib.Path(os.path.expanduser(os.fspath(home_dir))) if home_dir is not None else pathlib.Path.home()
    eff_gemini = pathlib.Path(os.path.expanduser(os.fspath(gemini_dir))) if gemini_dir is not None else (eff_home / ".gemini")

    discovery = discover_workspace_artifacts(workspace_path, home_dir=eff_home)
    if not discovery.get("ok"):
        return {
            "ok": False,
            "error": str(discovery.get("error") or "workspace_artifacts_unavailable"),
            "schemaVersion": ARTIFACT_SCHEMA_VERSION,
            "asOf": ts_to_iso(time.time()),
            "present": False,
            "workspacePath": discovery["workspacePath"],
            "artifactDir": discovery["artifactDir"],
            "isGitRepo": False,
            "repoCommonDir": "",
            "manifest": None,
            "tasks": [],
            "handoffs": [],
            "evidence": [],
            "correlation": {
                "ok": False,
                "workspacePath": discovery["workspacePath"],
                "isGitRepo": False,
                "repoCommonDir": "",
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
            "diagnostics": discovery["diagnostics"],
        }

    if sessions is None:
        if discovery.get("present"):
            prio_sids = [
                str(h.get("sessionId") or "")
                for h in discovery.get("handoffs") or ()
                if h.get("sessionId")
            ]
            prio_sids.extend(
                str(e.get("sessionId") or "")
                for e in discovery.get("evidence") or ()
                if e.get("sessionId")
            )
            eff_sessions: Sequence[Mapping[str, Any]] = _collect_native_sessions_readonly(
                eff_home,
                eff_gemini,
                priority_session_ids=prio_sids,
            )
        else:
            eff_sessions = ()
    else:
        eff_sessions = sessions

    correlation = correlate_workspace_artifacts(
        discovery["workspacePath"],
        eff_sessions,
        discovery=discovery,
        home_dir=eff_home,
    )

    return {
        "ok": True,
        "schemaVersion": ARTIFACT_SCHEMA_VERSION,
        "asOf": ts_to_iso(time.time()),
        "present": bool(discovery.get("present")),
        "workspacePath": discovery["workspacePath"],
        "artifactDir": discovery["artifactDir"],
        "isGitRepo": bool(discovery.get("isGitRepo")),
        "repoCommonDir": discovery["repoCommonDir"],
        "manifest": discovery["manifest"],
        "tasks": discovery["tasks"],
        "handoffs": discovery["handoffs"],
        "evidence": discovery["evidence"],
        "correlation": correlation,
        "diagnostics": discovery["diagnostics"],
    }
