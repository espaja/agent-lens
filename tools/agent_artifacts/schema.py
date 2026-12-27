"""Pinned on-disk schema, canonical evidence hashing, and linear O(N) secret redaction.

Zero external dependencies (Python 3.9+ stdlib only).
Keep canonical evidence keys and O(N) secret redaction aligned with standalone `gate.py`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
ARTIFACT_DIR_NAME = ".agent-artifacts"
MANIFEST_FILENAME = "manifest.json"
HANDOFFS_FILENAME = "handoffs.jsonl"
TASKS_DIR_NAME = "tasks"
EVIDENCE_DIR_NAME = "evidence"
BIN_DIR_NAME = "bin"
CLAUDE_PLANS_DIR_NAME = "claude-plans"
EVIDENCE_PRODUCER = "agent-artifacts/verify"

TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

VALID_GIT_MODES = ("local-exclude", "tracked", "hybrid")
VALID_GATE_MODES = ("cli+git", "git-only", "cli-only")
VALID_AGENTS = ("antigravity", "codex", "claude", "pi", "human")
VALID_STATUSES = ("in_progress", "ready_for_handoff", "blocked", "done")

ANTIGRAVITY_RULE_MAX_BYTES = 24000
CODEX_PROJECT_DOC_MAX_BYTES = 32768
RECOMMENDED_AGENTS_MD_MAX_BYTES = 8192
MAX_TAIL_CHARS = 8192
MAX_READ_BYTES = 256 * 1024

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
# Strictly linear O(N) secret redaction (no backtracking regexes)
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
    """Linear O(N) PEM private key redactor; fails closed on unterminated blocks."""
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
        # Fail closed monotonically to enclosing quote or end-of-text.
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
    """Linear O(N) scanner for scheme://user:pass@host credentials."""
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
    """Linear O(len(seg)) scanner for non-JWT known tokens in a dot-free segment."""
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
    """Linear O(N) scanner for API keys, cloud tokens, and JWTs."""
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
    """Strictly linear O(N) secret redaction across PEM keys, URLs, headers, KVs, and tokens."""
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
    """Return True if `redact_secrets(text)` would modify the input."""
    raw = str(text or "")
    if not raw:
        return False
    return redact_secrets(raw) != raw


# ---------------------------------------------------------------------------
# Timestamps, IDs, Paths, and Canonical Evidence Hash
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    """Return canonical UTC ISO-8601 timestamp with microsecond precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_now_compact() -> str:
    """Return compact UTC timestamp safe for filenames and backups."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def parse_iso_timestamp(ts: str) -> Optional[float]:
    """Parse ISO-8601 UTC timestamp string into POSIX epoch seconds."""
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def validate_task_id(task_id: str) -> str:
    """Validate task_id against pinned regex `^[a-z0-9][a-z0-9._-]{0,63}$`."""
    tid = str(task_id or "").strip()
    if not TASK_ID_RE.fullmatch(tid):
        raise ValueError(
            f"Invalid task_id {tid!r}: must match ^[a-z0-9][a-z0-9._-]{{0,63}}$"
        )
    return tid


def normalize_rel_path(workspace: Path, raw_path: str) -> str:
    """Validate and normalize a workspace-relative POSIX path (rejects traversal)."""
    cleaned = str(raw_path or "").strip().replace("\\", "/")
    if not cleaned:
        raise ValueError("Relative path must not be empty")
    if cleaned.startswith("/") or "\x00" in cleaned:
        raise ValueError(f"Path must be workspace-relative: {raw_path!r}")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Path must not escape workspace root: {raw_path!r}")
    ws_real = os.path.realpath(str(workspace))
    candidate = os.path.normpath(os.path.join(ws_real, *parts))
    if candidate != ws_real and not candidate.startswith(ws_real + os.sep):
        raise ValueError(f"Path escapes workspace root: {raw_path!r}")
    return "/".join(parts)


def make_workspace_id(workspace: Path) -> str:
    """Compute stable, privacy-safe workspaceId slug + short digest."""
    resolved = os.path.realpath(str(workspace))
    base = Path(resolved).name.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:32] or "workspace"
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}"


def compute_evidence_sha256(record: Mapping[str, Any]) -> str:
    """Compute exact 15-field canonical SHA-256 hex digest for verification evidence."""
    canonical = {key: record.get(key) for key in CANONICAL_EVIDENCE_HASH_KEYS}
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_evidence_record(record: Any) -> Tuple[bool, str]:
    """Validate script-generated verification evidence producer, schema, and outputSha256."""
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


def validate_manifest(data: Any) -> Tuple[bool, str]:
    """Validate `.agent-artifacts/manifest.json` structure."""
    if not isinstance(data, dict):
        return False, "manifest.json must be a JSON object"
    if data.get("schemaVersion") != SCHEMA_VERSION:
        return False, f"Unsupported manifest schemaVersion: {data.get('schemaVersion')!r}"
    if data.get("artifactDir") != ARTIFACT_DIR_NAME:
        return False, f"Unexpected artifactDir: {data.get('artifactDir')!r}"
    if data.get("gitMode") not in VALID_GIT_MODES:
        return False, f"Invalid gitMode: {data.get('gitMode')!r}"
    if data.get("gateMode") not in VALID_GATE_MODES:
        return False, f"Invalid gateMode: {data.get('gateMode')!r}"
    active = data.get("activeTaskId")
    if active is not None and (not isinstance(active, str) or not TASK_ID_RE.fullmatch(active)):
        return False, f"Invalid activeTaskId: {active!r}"
    if not isinstance(data.get("canonicalDeliverables"), dict):
        return False, "canonicalDeliverables must be an object"
    return True, "ok"


def validate_handoff_record(record: Any) -> Tuple[bool, str]:
    """Validate one parsed JSONL record from `handoffs.jsonl`."""
    if not isinstance(record, dict):
        return False, "Handoff entry must be a JSON object"
    if record.get("schemaVersion") != SCHEMA_VERSION:
        return False, f"Unsupported handoff schemaVersion: {record.get('schemaVersion')!r}"
    tid = record.get("taskId")
    if not isinstance(tid, str) or not TASK_ID_RE.fullmatch(tid):
        return False, f"Invalid taskId: {tid!r}"
    if record.get("agent") not in VALID_AGENTS:
        return False, f"Invalid agent: {record.get('agent')!r}"
    if record.get("status") not in VALID_STATUSES:
        return False, f"Invalid status: {record.get('status')!r}"
    summary = record.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return False, "Handoff summary must be a non-empty string"
    if parse_iso_timestamp(str(record.get("ts") or "")) is None:
        return False, f"Invalid handoff timestamp: {record.get('ts')!r}"
    for list_field in ("deliverables", "evidenceRefs", "nextSteps", "openQuestions"):
        val = record.get(list_field)
        if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
            return False, f"Handoff field {list_field!r} must be a list of strings"
    return True, "ok"


def atomic_write_text(path: Path, content: str, *, mode: Optional[int] = None) -> None:
    """Atomically write UTF-8 text via sibling temporary file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                return
        raise


def append_jsonl_atomic(path: Path, record: Mapping[str, Any]) -> str:
    """Atomically append one single-line JSON record using O_APPEND."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
    raw = line.encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        written = 0
        while written < len(raw):
            n = os.write(fd, raw[written:])
            if n <= 0:
                raise OSError("Short write appending to JSONL ledger")
            written += n
    finally:
        os.close(fd)
    return line


def bounded_tail(text: str, max_chars: int = MAX_TAIL_CHARS) -> str:
    """Return the trailing `max_chars` characters of text."""
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]
