#!/usr/bin/env python3
"""Self-contained portable artifact gate for 4 CLIs and Git pre-commit.

IMPORTANT: This file is copied directly into `<workspace>/.agent-artifacts/bin/gate.py`
by `agent-artifacts init`. It MUST remain 100% standalone Python 3.9+ stdlib with ZERO
imports from `tools.agent_artifacts` or `lens_data`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
ARTIFACT_DIR_NAME = ".agent-artifacts"
MANIFEST_FILENAME = "manifest.json"
HANDOFFS_FILENAME = "handoffs.jsonl"
EVIDENCE_PRODUCER = "agent-artifacts/verify"
MAX_READ_BYTES = 256 * 1024
MAX_HANDOFF_BYTES = 4 * 1024 * 1024
MAX_NON_GIT_SCAN_FILES = 5000

TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
VALID_GIT_MODES = ("local-exclude", "tracked", "hybrid")
VALID_GATE_MODES = ("cli+git", "git-only", "cli-only")
VALID_AGENTS = ("antigravity", "codex", "claude", "pi", "human")
VALID_STATUSES = ("in_progress", "ready_for_handoff", "blocked", "done")
VALID_ADAPTERS = (
    "cli",
    "antigravity-stop",
    "codex-stop",
    "claude-stop",
    "pi-settle",
    "git-pre-commit",
)

CANONICAL_EVIDENCE_HASH_KEYS: Tuple[str, ...] = (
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

# ---------------------------------------------------------------------------
# Strictly linear O(N) secret redaction (mirrored from schema.py)
# ---------------------------------------------------------------------------

_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----")
_URL_SCHEME_RE = re.compile(
    r"(?:https?|ftp|ssh|git|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?)://",
    re.IGNORECASE,
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(Authorization[ \t]*:[ \t]*)(?:(Bearer|Basic|Token)[ \t]+)?([^\s'\",;]+)"
)
_BEARER_STANDALONE_RE = re.compile(
    r"(?i)\b(Bearer|Basic)[ \t]+([A-Za-z0-9._~+/=-]{8,})"
)
_COOKIE_HEADER_RE = re.compile(r"(?i)(?<![A-Za-z0-9_-])((?:Set-)?Cookie[ \t]*:[ \t]*)([^\r\n]+)")
_KV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r'("?(?:[A-Z0-9_-]{0,40}[_-])?'
    r'(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|'
    r'client[_-]?secret|private[_-]?key|secret[_-]?key|token|secret|password|passwd|passphrase|cookie)"?)'
    r'([ \t]*[:=][ \t]*)'
    r'("[^"\r\n]*"|\'[^\'\r\n]*\'|[^\s,;\}\]\)\'"<>]+)'
)
_TOKEN_RUN_RE = re.compile(r"[A-Za-z0-9_.-]+")
_KNOWN_TOKEN_PREFIXES = (
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "glpat-",
    "sk-",
    "pk-",
    "AIza",
    "xox",
    "AKIA",
    "eyJ",
)
_FULL_REDACTED_RE = re.compile(r"^<REDACTED_[A-Z0-9_]+>$")

_SPRAWL_VERSION_RE = re.compile(r"^(.+?)(?:[-_]v(\d+)|[-_](?:sync|copy|backup|audit|old|new))$", re.IGNORECASE)
_HYBRID_EXCLUDED_PREFIXES = (
    ".agent-artifacts/deliverables/",
    ".agent-artifacts/evidence/",
    ".agent-artifacts/bin/",
    ".agent-artifacts/claude-plans/",
)
_HYBRID_EXCLUDED_TASK_DELIV_RE = re.compile(r"^\.agent-artifacts/tasks/[^/]+/deliverables(?:/|$)")
_NON_SUBSTANTIVE_ARTIFACT_PREFIXES = (
    ".agent-artifacts/manifest.json",
    ".agent-artifacts/handoffs.jsonl",
    ".agent-artifacts/evidence/",
    ".agent-artifacts/bin/",
    ".agent-artifacts/claude-plans/",
    ".agent-artifacts/.gitignore",
)
_INIT_SCAFFOLD_PATHS = frozenset({
    ".agents/hooks.json",
    ".codex/hooks.json",
    ".claude/settings.json",
    ".pi/extensions/artifact-gate.ts",
    ".gitattributes",
})
_BACKUP_NAME_RE = re.compile(r"\.bak\.\d{8}T\d{6}Z(?:\.\d+)?$")
_SKIP_SCAN_DIRS = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
})


def _is_full_redacted(val: str) -> bool:
    return bool(_FULL_REDACTED_RE.fullmatch(val.strip()))


def _apply_replacements(text: str, repls: List[Tuple[int, int, str]]) -> str:
    if not repls:
        return text
    repls.sort(key=lambda item: (item[0], item[1]))
    parts: List[str] = []
    pos = 0
    for start, end, rep in repls:
        if start < pos:
            continue
        parts.append(text[pos:start])
        parts.append(rep)
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def _scrub_pem_keys(text: str) -> str:
    if "PRIVATE KEY-----" not in text or "-----BEGIN " not in text:
        return text
    n = len(text)
    last_end = text.rfind("-----END ")
    has_more_end = last_end >= 0
    out_parts: List[str] = []
    pos = 0
    while pos < n:
        m_beg = _PEM_BEGIN_RE.search(text, pos)
        if m_beg is None:
            break
        out_parts.append(text[pos : m_beg.start()])
        out_parts.append("<REDACTED_PRIVATE_KEY>")
        m_end = None
        if has_more_end and m_beg.end() <= last_end:
            m_end = _PEM_END_RE.search(text, m_beg.end())
            if m_end is None:
                has_more_end = False
        if m_end is not None:
            pos = m_end.end()
            continue
        end_pos = m_beg.end()
        delim = ""
        if m_beg.start() >= 1 and text[m_beg.start() - 1] in ('"', "'"):
            delim = text[m_beg.start() - 1]
        if delim:
            while end_pos < n:
                ch = text[end_pos]
                if delim == '"' and ch == "\\" and end_pos + 1 < n:
                    end_pos += 2
                    continue
                if ch == delim:
                    break
                end_pos += 1
        else:
            end_pos = n
        pos = end_pos
    if not out_parts:
        return text
    out_parts.append(text[pos:])
    return "".join(out_parts)


def _scrub_url_userinfo(text: str) -> str:
    if "://" not in text or "@" not in text:
        return text
    n = len(text)
    repls: List[Tuple[int, int, str]] = []
    cursor = 0
    for m in _URL_SCHEME_RE.finditer(text):
        if m.start() < cursor:
            continue
        start = m.end()
        pos = start
        at_pos = -1
        while pos < n:
            ch = text[pos]
            if ch in ("/", " ", "\t", "\r", "\n", '"', "'", "<", ">"):
                break
            if ch == "@":
                at_pos = pos
                break
            pos += 1
        if at_pos > start:
            userinfo = text[start:at_pos]
            if not _is_full_redacted(userinfo):
                repls.append((start, at_pos, "<REDACTED_CREDENTIALS>"))
            cursor = at_pos + 1
        else:
            cursor = pos
    return _apply_replacements(text, repls)


def _is_word_ch(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _scrub_known_token_segment(
    seg: str,
    base_offset: int,
    start_is_boundary: bool,
    end_is_boundary: bool,
    repls: List[Tuple[int, int, str]],
) -> None:
    m = len(seg)
    if m < 14:
        return
    last_w = m - 1
    if not end_is_boundary:
        while last_w >= 0 and seg[last_w] != "-":
            last_w -= 1
    while last_w >= 0 and seg[last_w] == "-":
        last_w -= 1
    if last_w < 13:
        return

    xox_fail_until = -1
    p = 0
    while p <= last_w:
        if seg[p] == "-":
            p += 1
            continue
        dash = seg.find("-", p)
        if dash < 0:
            dash = m
        if p > 0 or start_is_boundary:
            if seg.startswith("glpat-", p):
                if (last_w + 1) - (p + 6) >= 12:
                    repls.append((base_offset + p, base_offset + last_w + 1, "<REDACTED_SECRET>"))
                    return
            elif seg.startswith("sk-", p) or seg.startswith("pk-", p):
                if (last_w + 1) - (p + 3) >= 12:
                    repls.append((base_offset + p, base_offset + last_w + 1, "<REDACTED_SECRET>"))
                    return
            elif seg.startswith("AIza", p):
                if (last_w + 1) - (p + 4) >= 20:
                    repls.append((base_offset + p, base_offset + last_w + 1, "<REDACTED_SECRET>"))
                    return
            elif (
                p > xox_fail_until
                and p + 5 <= m
                and seg.startswith("xox", p)
                and seg[p + 3] in "baprs"
                and seg[p + 4] == "-"
            ):
                stop = seg.find("_", p + 5)
                if stop < 0:
                    stop = m
                x_end = stop - 1
                if (stop < m and seg[stop] == "_") or (stop == m and not end_is_boundary):
                    while x_end >= p + 5 and seg[x_end] != "-":
                        x_end -= 1
                while x_end >= p + 5 and seg[x_end] == "-":
                    x_end -= 1
                if (x_end + 1) - (p + 5) >= 10:
                    repls.append((base_offset + p, base_offset + x_end + 1, "<REDACTED_SECRET>"))
                    p = x_end + 1
                    continue
                xox_fail_until = stop
            elif dash < m or end_is_boundary:
                if (
                    p + 4 <= dash
                    and seg.startswith("gh", p)
                    and seg[p + 2] in "pousr"
                    and seg[p + 3] == "_"
                    and (dash - (p + 4)) >= 10
                ):
                    repls.append((base_offset + p, base_offset + dash, "<REDACTED_SECRET>"))
                    p = dash + 1
                    continue
                if seg.startswith("github_pat_", p) and (dash - (p + 11)) >= 10:
                    repls.append((base_offset + p, base_offset + dash, "<REDACTED_SECRET>"))
                    p = dash + 1
                    continue
                if dash - p == 20 and seg.startswith("AKIA", p):
                    if all(("0" <= c <= "9") or ("A" <= c <= "Z") for c in seg[p + 4 : p + 20]):
                        repls.append((base_offset + p, base_offset + dash, "<REDACTED_SECRET>"))
                        p = dash + 1
                        continue
        p = dash + 1


def _scrub_known_tokens(text: str) -> str:
    if not any(pfx in text for pfx in _KNOWN_TOKEN_PREFIXES):
        return text
    n = len(text)
    repls: List[Tuple[int, int, str]] = []
    for m_run in _TOKEN_RUN_RE.finditer(text):
        r_start, r_end = m_run.start(), m_run.end()
        if r_end - r_start < 14:
            continue
        run = m_run.group(0)
        if not any(pfx in run for pfx in _KNOWN_TOKEN_PREFIXES):
            continue
        run_start_b = r_start == 0 or not _is_word_ch(text[r_start - 1])
        run_end_b = r_end == n or not _is_word_ch(text[r_end])
        if "." not in run:
            _scrub_known_token_segment(run, r_start, run_start_b, run_end_b, repls)
            continue

        segs: List[Tuple[int, int]] = []
        s_idx = 0
        m_len = len(run)
        while True:
            dot = run.find(".", s_idx)
            if dot < 0:
                segs.append((s_idx, m_len))
                break
            segs.append((s_idx, dot))
            s_idx = dot + 1

        num_segs = len(segs)
        k = 0
        while k < num_segs:
            s0, e0 = segs[k]
            matched_jwt = False
            if k + 2 < num_segs and (e0 - s0) >= 13:
                s1, e1 = segs[k + 1]
                s2, e2 = segs[k + 2]
                if (e1 - s1) >= 10 and (e2 - s2) >= 10:
                    seg2_end_b = (k + 2 < num_segs - 1) or run_end_b
                    w2 = e2 - 1
                    if not seg2_end_b:
                        while w2 >= s2 and run[w2] != "-":
                            w2 -= 1
                    while w2 >= s2 and run[w2] == "-":
                        w2 -= 1
                    if (w2 + 1) - s2 >= 10:
                        seg0_start_b = (k > 0) or run_start_b
                        search_p = s0
                        jwt_start = -1
                        while search_p <= e0 - 13:
                            hit = run.find("eyJ", search_p, e0)
                            if hit < 0 or (e0 - hit) < 13:
                                break
                            if (hit == s0 and seg0_start_b) or (hit > s0 and run[hit - 1] == "-"):
                                jwt_start = hit
                                break
                            search_p = hit + 3
                        if jwt_start >= 0:
                            if jwt_start > s0:
                                _scrub_known_token_segment(
                                    run[s0:jwt_start], r_start + s0, seg0_start_b, True, repls
                                )
                            repls.append((r_start + jwt_start, r_start + w2 + 1, "<REDACTED_SECRET>"))
                            matched_jwt = True
                            k += 3
            if not matched_jwt:
                seg_start_b = (k > 0) or run_start_b
                seg_end_b = (k < num_segs - 1) or run_end_b
                _scrub_known_token_segment(run[s0:e0], r_start + s0, seg_start_b, seg_end_b, repls)
                k += 1
    return _apply_replacements(text, repls)


def _replace_kv_match(match: re.Match) -> str:
    key_part = match.group(1)
    sep_part = match.group(2)
    val_part = match.group(3)
    if len(val_part) >= 2 and val_part[0] == val_part[-1] and val_part[0] in ('"', "'"):
        inner = val_part[1:-1]
        if not inner or _is_full_redacted(inner):
            return match.group(0)
        q = val_part[0]
        return f"{key_part}{sep_part}{q}<REDACTED_SECRET>{q}"
    if _is_full_redacted(val_part):
        return match.group(0)
    return f"{key_part}{sep_part}<REDACTED_SECRET>"


def _replace_auth_match(match: re.Match) -> str:
    prefix = match.group(1)
    scheme = match.group(2)
    secret_val = match.group(3)
    if _is_full_redacted(secret_val):
        return match.group(0)
    if scheme:
        return f"{prefix}{scheme} <REDACTED_SECRET>"
    return f"{prefix}<REDACTED_SECRET>"


def _replace_bearer_match(match: re.Match) -> str:
    scheme = match.group(1)
    token = match.group(2)
    if _is_full_redacted(token):
        return match.group(0)
    return f"{scheme} <REDACTED_SECRET>"


def _replace_cookie_match(match: re.Match) -> str:
    prefix = match.group(1)
    val = match.group(2).strip()
    if not val or _is_full_redacted(val):
        return match.group(0)
    return f"{prefix}<REDACTED_SECRET>"


def redact_secrets(text: str) -> str:
    out = str(text or "")
    if not out:
        return out
    out = _scrub_pem_keys(out)
    out = _scrub_url_userinfo(out)
    if ":" in out and "authorization" in out.lower():
        out = _AUTH_HEADER_RE.sub(_replace_auth_match, out)
    if ":" in out and "cookie" in out.lower():
        out = _COOKIE_HEADER_RE.sub(_replace_cookie_match, out)
    low = out.lower()
    if "bearer " in low or "basic " in low:
        out = _BEARER_STANDALONE_RE.sub(_replace_bearer_match, out)
    if ("=" in out or ":" in out) and any(
        stem in low for stem in ("key", "token", "secret", "pass", "cookie")
    ):
        out = _KV_SECRET_RE.sub(_replace_kv_match, out)
    out = _scrub_known_tokens(out)
    return out


def contains_secret(text: str) -> bool:
    raw = str(text or "")
    if not raw:
        return False
    return redact_secrets(raw) != raw


# ---------------------------------------------------------------------------
# Evidence & Safe File Reading Helpers
# ---------------------------------------------------------------------------


def compute_evidence_sha256(record: Mapping[str, Any]) -> str:
    canonical = {key: record.get(key) for key in CANONICAL_EVIDENCE_HASH_KEYS}
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_evidence_record(record: Any) -> Tuple[bool, str]:
    if not isinstance(record, dict):
        return False, "Evidence record must be a JSON object"
    if record.get("schemaVersion") != SCHEMA_VERSION:
        return False, f"Unsupported schemaVersion: {record.get('schemaVersion')!r}"
    if record.get("producer") != EVIDENCE_PRODUCER:
        return False, f"Untrusted evidence producer: {record.get('producer')!r}"
    recorded_hash = record.get("outputSha256")
    if not isinstance(recorded_hash, str) or len(recorded_hash) != 64:
        return False, "Missing or invalid outputSha256"
    expected_hash = compute_evidence_sha256(record)
    if not hmac.compare_digest(recorded_hash, expected_hash):
        return False, "Evidence outputSha256 mismatch (tampered)"
    exit_code = record.get("exitCode")
    passed = record.get("passed")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return False, "Invalid exitCode in evidence"
    if not isinstance(passed, bool):
        return False, "Invalid passed boolean in evidence"
    if passed != (exit_code == 0):
        return False, "Evidence passed flag disagrees with exitCode"
    return True, "ok"


def _parse_iso_ts(ts: str) -> Optional[float]:
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _read_bounded_nofollow(path: Path, workspace_root: Path, max_bytes: int = MAX_READ_BYTES) -> Tuple[Optional[str], str]:
    """Read a regular file inside `workspace_root` without following symlinks."""
    ws_real = os.path.realpath(str(workspace_root))
    try:
        parent_real = os.path.realpath(str(path.parent))
    except OSError as exc:
        return None, f"Cannot resolve parent directory: {exc}"
    if parent_real != ws_real and not parent_real.startswith(ws_real + os.sep):
        return None, f"Path escapes workspace root: {path}"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        return None, f"Cannot open file safely ({path.name}): {exc}"
    try:
        st = os.fstat(fd)
        if st.st_size > max_bytes:
            return None, f"File exceeds bounded read limit ({max_bytes} bytes): {path.name}"
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, f"File exceeds bounded read limit ({max_bytes} bytes): {path.name}"
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("utf-8"), ""
    except UnicodeDecodeError as exc:
        return None, f"Invalid UTF-8 in {path.name}: {exc}"


def _run_git_ro(workspace: Path, args: Sequence[str], timeout: float = 4.0) -> Tuple[Optional[bytes], str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_COMMON_DIR",
            "GIT_PREFIX",
            "GIT_SUPER_PREFIX",
        }
    }
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        return None, proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
    return proc.stdout, ""


def _is_git_repo(workspace: Path) -> bool:
    out, err = _run_git_ro(workspace, ["rev-parse", "--is-inside-work-tree"])
    return not err and out is not None and out.decode("utf-8", errors="replace").strip() == "true"


def find_workspace_root(start_dir: Optional[str]) -> Optional[Path]:
    """Walk upward from start_dir (and fallback to script ancestor) for `.agent-artifacts/manifest.json`."""
    candidates: List[Path] = []
    if start_dir:
        candidates.append(Path(os.path.expanduser(start_dir)).resolve())
    candidates.append(Path.cwd().resolve())
    script_path = Path(__file__).resolve()
    if script_path.parent.name == "bin" and script_path.parent.parent.name == ARTIFACT_DIR_NAME:
        candidates.append(script_path.parent.parent.parent)

    visited = set()
    for base in candidates:
        cur = base if base.is_dir() else base.parent
        while True:
            key = str(cur)
            if key in visited:
                break
            visited.add(key)
            if (cur / ARTIFACT_DIR_NAME / MANIFEST_FILENAME).is_file():
                return cur
            if cur.parent == cur:
                break
            cur = cur.parent
    return None


def _strip_dot_slash(rel_posix: str) -> str:
    norm = rel_posix.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_substantive_path(rel_posix: str) -> bool:
    norm = _strip_dot_slash(rel_posix)
    if not norm:
        return False
    if norm == ARTIFACT_DIR_NAME or norm == f"{ARTIFACT_DIR_NAME}/":
        return False
    for prefix in _NON_SUBSTANTIVE_ARTIFACT_PREFIXES:
        if norm == prefix.rstrip("/") or norm.startswith(prefix):
            return False
    return True


def _git_dirty_files(workspace: Path) -> List[str]:
    raw, err = _run_git_ro(workspace, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    if err or raw is None:
        return []
    tokens = raw.split(b"\x00")
    files: List[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if len(tok) < 4:
            continue
        status_xy = tok[:2].decode("ascii", errors="replace")
        path_str = os.fsdecode(tok[3:]).replace("\\", "/")
        if status_xy[0] in ("R", "C") or status_xy[1] in ("R", "C"):
            # Porcelain -z emits destination then source path for renames/copies.
            idx += 1
        if path_str:
            files.append(path_str)
    return files


def _is_init_scaffolding_file(workspace: Path, rel_posix: str, manifest_mtime: Optional[float]) -> bool:
    norm = _strip_dot_slash(rel_posix)
    is_scaffold_name = norm in _INIT_SCAFFOLD_PATHS or bool(_BACKUP_NAME_RE.search(norm))
    if not is_scaffold_name or manifest_mtime is None:
        return False
    try:
        mtime = (workspace / norm).lstat().st_mtime_ns / 1_000_000_000.0
    except OSError:
        return False
    return mtime <= manifest_mtime + 1.0


def _git_staged_files(workspace: Path) -> List[str]:
    raw, err = _run_git_ro(workspace, ["diff", "--cached", "--name-only", "-z"])
    if err or raw is None:
        return []
    return [os.fsdecode(p).replace("\\", "/") for p in raw.split(b"\x00") if p]


def _max_mtime_for_paths(workspace: Path, rel_paths: Sequence[str]) -> Optional[float]:
    newest: Optional[float] = None
    for rel in rel_paths:
        p = workspace / rel
        try:
            st = p.lstat()
        except OSError:
            continue
        mtime = st.st_mtime_ns / 1_000_000_000.0
        if newest is None or mtime > newest:
            newest = mtime
    return newest


def _non_git_modified_files(
    workspace: Path,
    baseline_ts: float,
    manifest_mtime: Optional[float],
) -> Tuple[List[str], Optional[float]]:
    """Detect substantive files modified strictly after `baseline_ts` in non-git workspaces."""
    modified: List[str] = []
    newest: Optional[float] = None
    scanned = 0
    ws_str = str(workspace)
    for dirpath, dirnames, filenames in os.walk(ws_str):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_SCAN_DIRS]
        rel_dir = os.path.relpath(dirpath, ws_str).replace("\\", "/")
        if rel_dir == ".":
            rel_dir = ""
        # Prune non-substantive subtrees inside .agent-artifacts
        if rel_dir == ARTIFACT_DIR_NAME:
            dirnames[:] = [d for d in dirnames if d == "tasks"]
        for fname in filenames:
            scanned += 1
            if scanned > MAX_NON_GIT_SCAN_FILES:
                return modified, newest
            rel_posix = f"{rel_dir}/{fname}" if rel_dir else fname
            if not _is_substantive_path(rel_posix):
                continue
            if _is_init_scaffolding_file(workspace, rel_posix, manifest_mtime):
                continue
            full = os.path.join(dirpath, fname)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            mtime = st.st_mtime_ns / 1_000_000_000.0
            if mtime > baseline_ts:
                modified.append(rel_posix)
                if newest is None or mtime > newest:
                    newest = mtime
    return modified, newest


def _detect_deliverable_sprawl(workspace: Path) -> List[str]:
    """Detect advisory deliverable sprawl (e.g. `.tmp/*-v2`/`-v3` sibling copies)."""
    warnings: List[str] = []
    scan_dirs: List[Tuple[str, Path]] = []
    tmp_dir = workspace / ".tmp"
    if tmp_dir.is_dir():
        scan_dirs.append((".tmp", tmp_dir))
    tasks_dir = workspace / ARTIFACT_DIR_NAME / "tasks"
    if tasks_dir.is_dir():
        try:
            for task_entry in sorted(tasks_dir.iterdir()):
                deliv = task_entry / "deliverables"
                if deliv.is_dir():
                    scan_dirs.append((f".agent-artifacts/tasks/{task_entry.name}/deliverables", deliv))
        except OSError:
            return warnings

    for label, directory in scan_dirs:
        try:
            names = sorted(p.name for p in directory.iterdir() if not p.name.startswith("."))
        except OSError:
            continue
        stem_groups: Dict[str, List[str]] = {}
        flagged_versioned: List[str] = []
        for name in names:
            m = _SPRAWL_VERSION_RE.match(name)
            if m:
                stem = m.group(1).lower()
                stem_groups.setdefault(stem, []).append(name)
                if m.group(2) and int(m.group(2)) >= 2:
                    flagged_versioned.append(name)
            else:
                stem_groups.setdefault(name.lower(), []).append(name)
        for stem, members in sorted(stem_groups.items()):
            has_suffix_copy = any(_SPRAWL_VERSION_RE.match(item) for item in members)
            if len(members) >= 2 and has_suffix_copy:
                warnings.append(
                    f"Advisory deliverable sprawl in {label}/ for stem '{stem}': {', '.join(members)}. "
                    "Consolidate into canonical task deliverables."
                )
            elif len(members) == 1 and members[0] in flagged_versioned:
                warnings.append(
                    f"Advisory versioned copy in {label}/{members[0]}. "
                    "Keep a single canonical deliverable path."
                )
    return warnings


def _check_evidence_file(
    workspace: Path,
    rel_ref: str,
) -> Dict[str, Any]:
    """Load and cryptographically verify one evidence JSON file."""
    cleaned = str(rel_ref or "").strip().replace("\\", "/")
    result: Dict[str, Any] = {
        "ref": cleaned,
        "exists": False,
        "integrityValid": False,
        "passed": False,
        "exitCode": None,
        "reason": "",
    }
    if not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/"):
        result["reason"] = f"Invalid evidence path reference: {rel_ref!r}"
        return result
    target = workspace / cleaned
    if not target.exists():
        result["reason"] = f"Referenced evidence file missing: {cleaned}"
        return result
    result["exists"] = True
    raw, err = _read_bounded_nofollow(target, workspace, max_bytes=MAX_READ_BYTES)
    if err or raw is None:
        result["reason"] = err or "Unable to read evidence file"
        return result
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        result["reason"] = f"Invalid JSON in evidence {cleaned}: {exc}"
        return result
    valid, reason = verify_evidence_record(parsed)
    result["integrityValid"] = valid
    result["passed"] = bool(parsed.get("passed")) if isinstance(parsed, dict) else False
    result["exitCode"] = parsed.get("exitCode") if isinstance(parsed, dict) else None
    result["reason"] = reason
    return result


def _handoff_is_fresh(
    handoff: Mapping[str, Any],
    handoffs_file_mtime: Optional[float],
    max_changed_mtime: Optional[float],
) -> bool:
    if max_changed_mtime is None:
        return True
    ts_str = str(handoff.get("ts") or "")
    ho_epoch = _parse_iso_ts(ts_str)
    if ho_epoch is None:
        return False
    has_fractional = "." in ts_str
    if ho_epoch >= max_changed_mtime:
        return True
    if handoffs_file_mtime is not None and handoffs_file_mtime >= max_changed_mtime:
        if not has_fractional and (ho_epoch + 1.5) >= max_changed_mtime:
            return True
        if (ho_epoch + 0.25) >= max_changed_mtime:
            return True
    return False


def evaluate_gate(
    workspace_hint: Optional[str] = None,
    *,
    adapter: str = "cli",
    require_evidence: bool = False,
    session_id: str = "",
) -> Dict[str, Any]:
    """Evaluate deterministic workspace artifact gate."""
    workspace = find_workspace_root(workspace_hint)
    if workspace is None:
        return {
            "passed": True,
            "workspace": str(Path(workspace_hint).resolve()) if workspace_hint else str(Path.cwd().resolve()),
            "adapter": adapter,
            "reasons": [],
            "warnings": ["No .agent-artifacts/manifest.json found; gate inactive."],
            "activeTaskId": None,
            "gitMode": None,
            "dirtyFiles": [],
            "stagedFiles": [],
            "latestHandoff": None,
            "evidenceChecked": [],
        }

    reasons: List[str] = []
    warnings: List[str] = []
    evidence_checked: List[Dict[str, Any]] = []

    manifest_path = workspace / ARTIFACT_DIR_NAME / MANIFEST_FILENAME
    manifest_raw, manifest_err = _read_bounded_nofollow(manifest_path, workspace)
    manifest: Optional[Dict[str, Any]] = None
    if manifest_err or manifest_raw is None:
        reasons.append(f"Cannot read {ARTIFACT_DIR_NAME}/{MANIFEST_FILENAME}: {manifest_err}")
    else:
        try:
            parsed_manifest = json.loads(manifest_raw)
        except json.JSONDecodeError as exc:
            reasons.append(f"Invalid JSON in {ARTIFACT_DIR_NAME}/{MANIFEST_FILENAME}: {exc}")
        else:
            if not isinstance(parsed_manifest, dict) or parsed_manifest.get("schemaVersion") != SCHEMA_VERSION:
                reasons.append("manifest.json must be a JSON object with schemaVersion == 1")
            elif parsed_manifest.get("gitMode") not in VALID_GIT_MODES:
                reasons.append(f"manifest.json has invalid gitMode: {parsed_manifest.get('gitMode')!r}")
            else:
                manifest = parsed_manifest

    active_task_id: Optional[str] = manifest.get("activeTaskId") if manifest else None
    git_mode: Optional[str] = manifest.get("gitMode") if manifest else None

    # Parse handoffs.jsonl and check JSON validity + secret redaction
    handoffs_path = workspace / ARTIFACT_DIR_NAME / HANDOFFS_FILENAME
    handoffs: List[Dict[str, Any]] = []
    handoffs_mtime: Optional[float] = None
    if handoffs_path.exists():
        try:
            handoffs_mtime = handoffs_path.lstat().st_mtime_ns / 1_000_000_000.0
        except OSError:
            handoffs_mtime = None
        ho_raw, ho_err = _read_bounded_nofollow(handoffs_path, workspace, max_bytes=MAX_HANDOFF_BYTES)
        if ho_err or ho_raw is None:
            reasons.append(f"Cannot read {ARTIFACT_DIR_NAME}/{HANDOFFS_FILENAME}: {ho_err}")
        else:
            for lineno, line in enumerate(ho_raw.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                if contains_secret(stripped):
                    reasons.append(f"Unredacted secret detected in handoffs.jsonl line {lineno}")
                try:
                    rec = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    reasons.append(f"Invalid JSON in handoffs.jsonl line {lineno}: {exc}")
                    continue
                if (
                    not isinstance(rec, dict)
                    or rec.get("schemaVersion") != SCHEMA_VERSION
                    or not isinstance(rec.get("taskId"), str)
                    or not TASK_ID_RE.fullmatch(rec["taskId"])
                    or rec.get("status") not in VALID_STATUSES
                    or not isinstance(rec.get("summary"), str)
                    or not rec["summary"].strip()
                ):
                    reasons.append(f"Malformed handoff record in handoffs.jsonl line {lineno}")
                    continue
                handoffs.append(rec)

    # Pick latest relevant handoff
    latest_handoff: Optional[Dict[str, Any]] = None
    if handoffs:
        if active_task_id:
            matching = [h for h in handoffs if h.get("taskId") == active_task_id]
            if matching:
                latest_handoff = matching[-1]
        if latest_handoff is None:
            latest_handoff = handoffs[-1]
        if session_id:
            session_matches = [
                h
                for h in handoffs
                if h.get("sessionId") == session_id
                and (not active_task_id or h.get("taskId") == active_task_id)
            ]
            if session_matches:
                latest_handoff = session_matches[-1]

    # Always scan evidence files for active task to catch any tampering
    checked_refs = set()
    if active_task_id:
        ev_dir = workspace / ARTIFACT_DIR_NAME / "evidence" / active_task_id
        if ev_dir.is_dir():
            try:
                ev_files = sorted(p for p in ev_dir.iterdir() if p.suffix == ".json")
            except OSError:
                ev_files = []
            for ev_path in ev_files:
                rel = f"{ARTIFACT_DIR_NAME}/evidence/{active_task_id}/{ev_path.name}"
                checked_refs.add(rel)
                chk = _check_evidence_file(workspace, rel)
                evidence_checked.append(chk)
                if not chk["integrityValid"]:
                    reasons.append(f"Evidence integrity failed ({rel}): {chk['reason']}")

    # Verify all evidenceRefs listed in latest_handoff
    valid_passing_evidence_count = sum(
        1 for item in evidence_checked if item["integrityValid"] and item["passed"]
    )
    if latest_handoff:
        ev_refs = latest_handoff.get("evidenceRefs")
        if isinstance(ev_refs, list):
            for ref in ev_refs:
                if not isinstance(ref, str) or not ref.strip():
                    reasons.append("Latest handoff contains an empty evidenceRef")
                    continue
                norm_ref = ref.strip().replace("\\", "/")
                chk = next((c for c in evidence_checked if c["ref"] == norm_ref), None)
                if chk is None:
                    chk = _check_evidence_file(workspace, norm_ref)
                    evidence_checked.append(chk)
                    if chk["integrityValid"] and chk["passed"]:
                        valid_passing_evidence_count += 1
                    if not chk["integrityValid"]:
                        reasons.append(f"Evidence integrity failed ({norm_ref}): {chk['reason']}")
                if chk["integrityValid"] and not chk["passed"]:
                    if latest_handoff.get("status") in ("ready_for_handoff", "done") or require_evidence:
                        reasons.append(
                            f"Referenced evidence {norm_ref} did not pass (exitCode={chk['exitCode']})"
                        )

    # Advisory deliverable sprawl check
    warnings.extend(_detect_deliverable_sprawl(workspace))

    # Inspect workspace changes (git vs non-git)
    in_git = _is_git_repo(workspace)
    dirty_files: List[str] = []
    staged_files: List[str] = []
    substantive_changes: List[str] = []
    max_change_mtime: Optional[float] = None

    if in_git:
        if adapter == "git-pre-commit":
            staged_files = _git_staged_files(workspace)
            if git_mode == "local-exclude":
                bad_staged = [
                    p
                    for p in staged_files
                    if p == ARTIFACT_DIR_NAME or p.startswith(f"{ARTIFACT_DIR_NAME}/")
                ]
                if bad_staged:
                    reasons.append(
                        f"{ARTIFACT_DIR_NAME}/ files staged under gitMode='local-exclude': "
                        f"{', '.join(bad_staged[:5])}. Unstage with 'git reset HEAD -- {ARTIFACT_DIR_NAME}'."
                    )
            elif git_mode == "hybrid":
                bad_hybrid = [
                    p
                    for p in staged_files
                    if any(p == pfx.rstrip("/") or p.startswith(pfx) for pfx in _HYBRID_EXCLUDED_PREFIXES)
                    or bool(_HYBRID_EXCLUDED_TASK_DELIV_RE.match(p))
                ]
                if bad_hybrid:
                    reasons.append(
                        f"Excluded {ARTIFACT_DIR_NAME} paths staged under gitMode='hybrid': "
                        f"{', '.join(bad_hybrid[:5])}."
                    )
            substantive_changes = [p for p in staged_files if _is_substantive_path(p)]
            max_change_mtime = _max_mtime_for_paths(workspace, substantive_changes)
        else:
            manifest_mtime: Optional[float] = None
            try:
                manifest_mtime = manifest_path.lstat().st_mtime_ns / 1_000_000_000.0
            except OSError:
                manifest_mtime = None
            dirty_files = _git_dirty_files(workspace)
            substantive_changes = [
                p
                for p in dirty_files
                if _is_substantive_path(p) and not _is_init_scaffolding_file(workspace, p, manifest_mtime)
            ]
            max_change_mtime = _max_mtime_for_paths(workspace, substantive_changes)
    else:
        # Non-git workspace: detect edits newer than latest handoff or manifest baseline
        manifest_mtime_ng: Optional[float] = None
        try:
            manifest_mtime_ng = manifest_path.lstat().st_mtime_ns / 1_000_000_000.0
        except OSError:
            manifest_mtime_ng = None
        baseline_ts: Optional[float] = None
        if latest_handoff is not None:
            baseline_ts = _parse_iso_ts(str(latest_handoff.get("ts") or ""))
            if handoffs_mtime is not None and (baseline_ts is None or handoffs_mtime > baseline_ts):
                baseline_ts = handoffs_mtime
        if baseline_ts is None and manifest is not None:
            baseline_ts = _parse_iso_ts(str(manifest.get("updatedAt") or manifest.get("createdAt") or ""))
            if manifest_mtime_ng is not None and (baseline_ts is None or manifest_mtime_ng > baseline_ts):
                baseline_ts = manifest_mtime_ng
        if baseline_ts is None:
            baseline_ts = manifest_mtime_ng if manifest_mtime_ng is not None else 0.0
        dirty_files, max_change_mtime = _non_git_modified_files(workspace, baseline_ts, manifest_mtime_ng)
        substantive_changes = list(dirty_files)

    # Enforce handoff freshness ONLY when substantive changes exist (never nag clean/read-only turns!)
    if substantive_changes:
        if latest_handoff is None:
            task_hint = active_task_id or "<task_id>"
            reasons.append(
                f"Workspace has {len(substantive_changes)} unrecorded change(s) and no handoff in "
                f"{ARTIFACT_DIR_NAME}/{HANDOFFS_FILENAME}. Run 'agent-artifacts handoff --task {task_hint} ...'."
            )
        elif not _handoff_is_fresh(latest_handoff, handoffs_mtime, max_change_mtime):
            task_hint = active_task_id or str(latest_handoff.get("taskId") or "<task_id>")
            reasons.append(
                f"Workspace has edits newer than the latest handoff ({latest_handoff.get('id', 'unknown')}). "
                f"Record a fresh handoff for task '{task_hint}'."
            )

        # Evidence requirement checks
        need_evidence = require_evidence or (
            adapter == "git-pre-commit"
            and latest_handoff is not None
            and latest_handoff.get("status") == "done"
        )
        if need_evidence and valid_passing_evidence_count == 0:
            task_hint = active_task_id or (
                str(latest_handoff.get("taskId")) if latest_handoff else "<task_id>"
            )
            reasons.append(
                f"No valid passing verification evidence found for task '{task_hint}'. "
                f"Run 'agent-artifacts verify --task {task_hint} -- <cmd>'."
            )
    elif require_evidence and valid_passing_evidence_count == 0:
        task_hint = active_task_id or "<task_id>"
        reasons.append(
            f"--require-evidence set but no valid passing verification evidence found for task '{task_hint}'."
        )

    return {
        "passed": len(reasons) == 0,
        "workspace": str(workspace),
        "adapter": adapter,
        "reasons": reasons,
        "warnings": warnings,
        "activeTaskId": active_task_id,
        "gitMode": git_mode,
        "dirtyFiles": dirty_files,
        "stagedFiles": staged_files,
        "latestHandoff": latest_handoff,
        "evidenceChecked": evidence_checked,
    }


def _read_stdin_json(stdin_text: Optional[str] = None) -> Dict[str, Any]:
    if stdin_text is not None:
        raw = stdin_text
    else:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        try:
            raw = sys.stdin.read(64 * 1024)
        except OSError:
            return {}
    raw = raw.strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _concise_reason(result: Mapping[str, Any]) -> str:
    reasons = result.get("reasons") or []
    return "; ".join(str(r) for r in reasons[:3]) if reasons else "Artifact gate check failed."


def run_gate(
    *,
    workspace: Optional[str] = None,
    cwd: Optional[str] = None,
    adapter: str = "cli",
    require_evidence: bool = False,
    json_output: bool = False,
    stdin_text: Optional[str] = None,
) -> Tuple[int, str, str]:
    """Execute one gate adapter and return `(exit_code, stdout_text, stderr_text)`."""
    if adapter not in VALID_ADAPTERS:
        return 2, "", f"Unknown gate adapter: {adapter!r}\n"

    explicit_dir = workspace or cwd

    if adapter == "antigravity-stop":
        payload = _read_stdin_json(stdin_text)
        if payload.get("continuationActive") is True:
            return 0, "{}\n", ""
        target_dir = explicit_dir or (payload.get("cwd") if isinstance(payload.get("cwd"), str) else None)
        conv_id = payload.get("conversationId") if isinstance(payload.get("conversationId"), str) else ""
        result = evaluate_gate(
            target_dir,
            adapter=adapter,
            require_evidence=require_evidence,
            session_id=conv_id,
        )
        if result["passed"]:
            return 0, "{}\n", ""
        # Antigravity strict camelCase protojson: exit 0 + decision:"continue"
        out = json.dumps({"decision": "continue", "reason": _concise_reason(result)}, ensure_ascii=False)
        return 0, out + "\n", ""

    if adapter in ("codex-stop", "claude-stop"):
        payload = _read_stdin_json(stdin_text)
        if payload.get("stop_hook_active") is True:
            return 0, "", ""
        target_dir = explicit_dir or (payload.get("cwd") if isinstance(payload.get("cwd"), str) else None)
        sess_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else ""
        result = evaluate_gate(
            target_dir,
            adapter=adapter,
            require_evidence=require_evidence,
            session_id=sess_id,
        )
        if result["passed"]:
            return 0, "", ""
        out = json.dumps({"decision": "block", "reason": _concise_reason(result)}, ensure_ascii=False)
        return 0, out + "\n", ""

    if adapter == "pi-settle":
        payload = _read_stdin_json(stdin_text) if stdin_text is not None else {}
        target_dir = explicit_dir or (payload.get("cwd") if isinstance(payload.get("cwd"), str) else None)
        result = evaluate_gate(target_dir, adapter=adapter, require_evidence=require_evidence)
        if json_output:
            code = 0 if result["passed"] else 2
            return code, json.dumps(result, indent=2, ensure_ascii=False) + "\n", ""
        if result["passed"]:
            return 0, "", ""
        return 2, _concise_reason(result) + "\n", ""

    if adapter == "git-pre-commit":
        result = evaluate_gate(explicit_dir, adapter=adapter, require_evidence=require_evidence)
        if json_output:
            code = 0 if result["passed"] else 1
            return code, json.dumps(result, indent=2, ensure_ascii=False) + "\n", ""
        warn_lines = [f"[agent-artifacts] WARN: {w}" for w in result["warnings"]]
        if result["passed"]:
            stderr_txt = ("\n".join(warn_lines) + "\n") if warn_lines else ""
            return 0, "", stderr_txt
        err_lines = [f"[agent-artifacts] BLOCK: {r}" for r in result["reasons"]] + warn_lines
        return 1, "", "\n".join(err_lines) + "\n"

    # Default CLI adapter
    result = evaluate_gate(explicit_dir, adapter="cli", require_evidence=require_evidence)
    if json_output:
        code = 0 if result["passed"] else 1
        return code, json.dumps(result, indent=2, ensure_ascii=False) + "\n", ""
    lines = [
        f"Gate: {'PASS' if result['passed'] else 'BLOCK'} (workspace={result['workspace']}, "
        f"activeTask={result['activeTaskId'] or 'none'})"
    ]
    for r in result["reasons"]:
        lines.append(f"  BLOCK: {r}")
    for w in result["warnings"]:
        lines.append(f"  WARN: {w}")
    return (0 if result["passed"] else 1), "\n".join(lines) + "\n", ""


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gate.py",
        description="Standalone deterministic workspace artifact gate.",
    )
    parser.add_argument("--workspace", default=None, help="Workspace directory path.")
    parser.add_argument("--cwd", default=None, help="Working directory path (alias for --workspace).")
    parser.add_argument(
        "--adapter",
        choices=VALID_ADAPTERS,
        default="cli",
        help="Hook adapter protocol.",
    )
    parser.add_argument(
        "--require-evidence",
        action="store_true",
        help="Require at least one valid passing verification evidence record.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON result (cli/pi-settle/git-pre-commit).")
    args = parser.parse_args(list(argv) if argv is not None else None)
    code, out, err = run_gate(
        workspace=args.workspace,
        cwd=args.cwd,
        adapter=args.adapter,
        require_evidence=args.require_evidence,
        json_output=args.json,
    )
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
