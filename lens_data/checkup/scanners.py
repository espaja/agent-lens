"""Deterministic, pure-local, read-only scanners for weekly checkup.

Strictly zero network requests, zero LLM calls, and stdin=DEVNULL on every
subprocess so headless background runs never block. Secret and hidden-Unicode
scanners execute in linear O(N) time and never persist raw secret values.
"""

from __future__ import annotations

import hashlib
import logging
import os
import pathlib
import re
import shlex
import stat
import subprocess
import time
from collections import Counter
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

from ..command_risk import analyze_command_risk
from ..config_scanner import estimate_tokens, scan_configured_hooks
from ..process_utils import get_boot_id, get_proc_cwd, get_proc_exe_path, get_proc_start_us
from ..schema import (
    WorkspaceNode,
    display_path,
    expand_home_path,
    line_count,
    safe_load_json,
    scrub_sensitive_text,
    slugify_id,
    ts_to_iso,
)
from ..settings import LensSettings, load_settings

_LOG = logging.getLogger(__name__)

MAX_TEXT_SCAN_BYTES = 512 * 1024
MAX_DIR_SCAN_FILES = 60_000
DEFAULT_DIR_SIZE_THRESHOLD_BYTES = 100 * 1024 * 1024  # 100 MiB
DEFAULT_STASH_AGE_DAYS = 7.0
DEFAULT_RULE_LINE_THRESHOLD = 150
DEFAULT_RULE_TOKEN_THRESHOLD = 1500
ANTIGRAVITY_RULE_MAX_BYTES = 24_000
CODEX_PROJECT_DOC_MAX_BYTES = 32_768
DEFAULT_SELF_STORAGE_THRESHOLD_BYTES = 500 * 1024 * 1024  # 500 MiB
DEFAULT_BACKUP_COUNT_THRESHOLD = 20
CHECKUP_OWNED_FILES = frozenset({
    "checkup_snapshot.json",
    "checkup_history.json",
    "checkup_suppressions.json",
})
CHECKUP_OWNED_PREFIXES = (".checkup_",)

_GIT_SCRUB_VARS = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
})

# Pure build / test cache directory names eligible for low-risk bucket ONLY when
# they contain zero non-cache suffixes, are not modified after last session, and
# are not provenance reverse-locked.
PURE_CACHE_DIR_NAMES = frozenset({
    "target",
    "node_modules",
    ".build",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    ".turbo",
    ".next",
    ".vite",
    ".mypy_cache",
    "coverage",
    "DerivedData",
})

# Temp / delivery / artifact directories that are scanned when large but NEVER
# qualify as pure build/test caches by name alone.
TEMP_ARTIFACT_DIR_NAMES = frozenset({
    ".tmp",
    ".recovery",
    ".delivery",
    "outputs",
    ".ui-loop",
    ".bounties",
    ".playwright-cli",
    "dist",
    "build",
})

CANDIDATE_SCAN_DIR_NAMES = PURE_CACHE_DIR_NAMES | TEMP_ARTIFACT_DIR_NAMES

# Suffixes considered build/cache artifacts inside pure build/test cache directories.
# Fail-closed: any suffix not in this set (such as .md, .txt, .tar.gz, .zip, .avi,
# .pdf, .db, .sqlite, .pem, .key, .csv, .png, etc.) is treated as non-cache.
CACHE_ONLY_SUFFIXES = frozenset({
    ".o",
    ".obj",
    ".a",
    ".lib",
    ".d",
    ".dep",
    ".rlib",
    ".rmeta",
    ".so",
    ".dylib",
    ".dll",
    ".exe",
    ".pyc",
    ".pyo",
    ".pyd",
    ".class",
    ".bc",
    ".ll",
    ".wasm",
    ".node",
    ".map",
    ".stamp",
    ".cache",
    ".idx",
    ".pack",
    ".rev",
    ".lock",
    ".swiftmodule",
    ".swiftdoc",
    ".swiftsourceinfo",
    ".abi.json",
    ".d.ts",
    ".js",
    ".mjs",
    ".cjs",
    ".css",
    ".tsbuildinfo",
    ".fingerprint",
    ".bin",
    ".dat",
    ".tag",
})

_COMPOUND_SUFFIXES = (
    ".tar.gz",
    ".tar.zst",
    ".tar.bz2",
    ".tar.xz",
    ".d.ts",
    ".abi.json",
)

# Linear O(N) secret patterns (no nested quantifiers / catastrophic backtracking)
_PEM_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_KNOWN_TOKEN_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("anthropic_api_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,160}\b")),
    ("openai_project_key", re.compile(r"\bsk-proj-[A-Za-z0-9_-]{16,200}\b")),
    ("api_secret_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,160}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,160}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,120}\b")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,120}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,120}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)
_KV_SECRET_LINE_RE = re.compile(
    r'(?i)(?:^|[\s{,])["\']?([A-Z0-9_-]{0,40}(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN|SECRET_KEY|CLIENT_SECRET|PRIVATE_KEY|PASSWORD|PASSWD|TOKEN))["\']?\s*[:=]\s*["\']?([A-Za-z0-9._/+=-]{14,220})["\']?'
)
_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:<redacted[^>]*>|\$\{?[A-Za-z0-9_]+\}?|your[_-]|example|placeholder|changeme|dummy|test[_-]|fake[_-]|xxx+|\*+|null|none|true|false)$"
)

# Hidden Unicode classes (O(N) single-pass lookup)
_ZERO_WIDTH_CODEPOINTS = frozenset({
    0x200B,  # ZERO WIDTH SPACE
    0x200C,  # ZERO WIDTH NON-JOINER
    0x200D,  # ZERO WIDTH JOINER
    0x2060,  # WORD JOINER
    0x00AD,  # SOFT HYPHEN
    0x180E,  # MONGOLIAN VOWEL SEPARATOR
})
_BIDI_CODEPOINTS = frozenset({
    0x061C,  # ARABIC LETTER MARK
    0x200E,  # LEFT-TO-RIGHT MARK
    0x200F,  # RIGHT-TO-LEFT MARK
    0x202A,  # LRE
    0x202B,  # RLE
    0x202C,  # PDF
    0x202D,  # LRO
    0x202E,  # RLO
    0x2066,  # LRI
    0x2067,  # RLI
    0x2068,  # FSI
    0x2069,  # PDI
})

# Static doc path / Locked by extraction
_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]{2,180})`")
_LOCKED_BY_LINE_RE = re.compile(r"(?i)\blocked\s+by\b\s*:?\s*(.+)$")
_KNOWN_CODE_EXTENSIONS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".sh", ".bash", ".zsh",
    ".md", ".json", ".yml", ".yaml", ".toml", ".css", ".html", ".sql",
    ".swift", ".rs", ".go", ".rb", ".java", ".kt", ".c", ".cc", ".cpp", ".h",
})
_KNOWN_REPO_PREFIXES = (
    "./", "scripts/", "lens_data/", "web/", "tests/", ".harness/", "src/",
    "docs/", "human/", ".agents/", ".claude/", ".codex/", ".gemini/", "macos/", "ci/",
)
_WILDCARD_GRANT_RE = re.compile(r"^(?:Bash|Shell|Command|Edit|Write|Read)\(\s*\*\s*\)$", re.IGNORECASE)
_NPX_PINNED_RE = re.compile(
    r"^(?:@[^/@\s]+/)?[^/@\s]+@[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_UVX_PINNED_RE = re.compile(
    r"^[A-Za-z0-9._-]+(?:\[[A-Za-z0-9.,_-]+\])?(?:==[0-9]+(?:\.[0-9]+)*(?:[A-Za-z0-9._+-]*)?|@[0-9]+(?:\.[0-9]+)*(?:[A-Za-z0-9._+-]*)?|@git\+[^@\s]+@[0-9a-fA-F]{7,40})$"
)
_NPX_VALUE_FLAGS = frozenset({
    "-c",
    "--call",
    "--userconfig",
    "--cache",
    "--prefix",
    "--registry",
    "-n",
    "--node-arg",
})
_UNAMBIGUOUS_NON_GIT_CACHE_NAMES = frozenset({
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    ".mypy_cache",
    ".vite",
    ".next",
    ".turbo",
    "DerivedData",
})
_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".py", ".sh", ".ts")

_ORPHAN_DEV_PATTERNS = re.compile(
    r"(?i)(?:swiftpm-testing-helper|mcp[-_ ]?server|\bmcp\b|codex\s+app-server|node_repl|"
    r"vitest|pytest|\bjest\b|playwright|tsserver|esbuild|\bvite\b|webpack|uvicorn|gunicorn)"
)
_EXCLUDED_PROCESS_PATTERNS = re.compile(
    r"(?i)(?:Antigravity\.app|language_server|Visual Studio Code\.app|Cursor\.app|Windsurf\.app|lens_data\.server|BackreadMenuBar)"
)


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_SCRUB_VARS}
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_cmd_headless(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: float = 3.0,
) -> Tuple[int, bytes, bytes, str]:
    """Run a read-only subprocess with stdin closed (DEVNULL) and strict timeout."""
    try:
        proc = subprocess.run(
            list(argv),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr, ""
    except subprocess.TimeoutExpired:
        return -1, b"", b"", "timeout"
    except OSError as exc:
        return -1, b"", b"", f"os_error:{type(exc).__name__}"


def _run_git_ro(repo_dir: str, args: Sequence[str], *, timeout: float = 3.0) -> Tuple[Optional[bytes], str]:
    if not repo_dir or not os.path.isdir(repo_dir):
        return None, "repo_missing"
    rc, out, err, run_err = run_cmd_headless(
        ["git", "-c", "core.fsmonitor=false", "--no-optional-locks", "-C", repo_dir, *args],
        env=_clean_git_env(),
        timeout=timeout,
    )
    if run_err:
        return None, f"git_{run_err}"
    if rc != 0:
        msg = err.decode("utf-8", errors="replace").strip()[:140]
        return None, f"git_error:{msg or rc}"
    return out, ""


def _irreversible_digest(raw_value: str) -> str:
    return "sha256:" + hashlib.sha256(raw_value.encode("utf-8", errors="replace")).hexdigest()[:16]


def _normalize_suffix(filename: str) -> str:
    low = filename.lower()
    for comp in _COMPOUND_SUFFIXES:
        if low.endswith(comp):
            return comp
    base, ext = os.path.splitext(low)
    if ext:
        return ext
    if base.startswith(".") and len(base) > 1:
        return base
    return "<noext>"


def scan_text_for_secrets_linear(text: str) -> List[Dict[str, Any]]:
    """Single-pass O(N) secret scanner returning ONLY location, type, and irreversible digest.

    Never returns raw credential values or plaintext substrings.
    """
    if not text:
        return []
    hits: List[Dict[str, Any]] = []
    seen: Set[Tuple[int, str]] = set()
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line:
            continue
        # Scan complete line linearly (all patterns use simple bounded character classes, O(N) on bounded input).
        scan_line = line

        if _PEM_HEADER_RE.search(scan_line):
            digest = _irreversible_digest(f"pem:{lineno}:{scan_line.strip()[:64]}")
            key = (lineno, digest)
            if key not in seen:
                seen.add(key)
                hits.append({
                    "line": lineno,
                    "secretType": "private_key_pem",
                    "keyHint": "PEM_PRIVATE_KEY",
                    "digest": digest,
                })

        line_digests: Set[str] = set()
        for sec_type, pat in _KNOWN_TOKEN_PATTERNS:
            for m in pat.finditer(scan_line):
                val = m.group(0)
                if "<REDACTED" in val:
                    continue
                digest = _irreversible_digest(val)
                if (lineno, digest) not in seen:
                    seen.add((lineno, digest))
                    line_digests.add(digest)
                    hits.append({
                        "line": lineno,
                        "secretType": sec_type,
                        "keyHint": sec_type.upper(),
                        "digest": digest,
                    })

        for m in _KV_SECRET_LINE_RE.finditer(scan_line):
            k_name = m.group(1).strip()
            raw_val = m.group(2).strip()
            if not raw_val or _PLACEHOLDER_RE.match(raw_val) or "<REDACTED" in raw_val:
                continue
            if raw_val.startswith(("/", "~/", "http://", "https://", "file://")):
                continue
            # Require at least some character diversity so plain words don't trip
            if len(set(raw_val)) < 5:
                continue
            digest = _irreversible_digest(raw_val)
            if digest in line_digests or (lineno, digest) in seen:
                continue
            seen.add((lineno, digest))
            hits.append({
                "line": lineno,
                "secretType": "hardcoded_secret_kv",
                "keyHint": k_name[:48],
                "digest": digest,
            })

    return hits


def scan_text_for_hidden_unicode(text: str) -> Dict[str, Any]:
    """Single-pass O(N) detector for zero-width, Bidi override/isolate, and Tag Unicode chars."""
    if not text:
        return {"totalCount": 0, "classes": [], "samples": []}
    classes: Set[str] = set()
    samples: List[Dict[str, Any]] = []
    total = 0
    line = 1
    col = 1
    for idx, ch in enumerate(text):
        cp = ord(ch)
        if ch == "\n":
            line += 1
            col = 1
            continue
        cls = ""
        if cp in _ZERO_WIDTH_CODEPOINTS or (cp == 0xFEFF and idx > 0):
            cls = "zero_width"
        elif cp in _BIDI_CODEPOINTS:
            cls = "bidi"
        elif 0xE0000 <= cp <= 0xE007F:
            cls = "tag"
        if cls:
            total += 1
            classes.add(cls)
            if len(samples) < 10:
                samples.append({
                    "line": line,
                    "col": col,
                    "codepoint": f"U+{cp:04X}",
                    "class": cls,
                })
        col += 1
    return {
        "totalCount": total,
        "classes": sorted(classes),
        "samples": samples,
    }


def _read_bounded_text(path: pathlib.Path, max_bytes: int = MAX_TEXT_SCAN_BYTES) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        st = path.stat()
        if st.st_size > max_bytes:
            return None
        raw = path.read_bytes()
        if b"\x00" in raw:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _read_failure(path: pathlib.Path) -> str:
    """Distinguish deliberate size limits from other I/O failures."""
    try:
        if path.stat().st_size > MAX_TEXT_SCAN_BYTES:
            return "file_too_large"
    except OSError:
        return "file_stat_failed"
    return "file_read_failed"


def explain_backup_limit(failure: Dict[str, Any], home: pathlib.Path) -> Dict[str, Any]:
    """Attach current metadata to an old failure without changing its recorded cause."""
    if failure.get("scope") != "config_parse" or failure.get("error") not in ("file_read_failed", "file_too_large"):
        return failure
    display = failure.get("displayPath")
    if not isinstance(display, str) or not display.startswith("~/"):
        return failure
    # Only the same immediate backup locations covered by scan_multi_agent_configs.
    # Do not follow links, accept arbitrary snapshot paths or read any contents.
    parent, _, name = display[2:].rpartition("/")
    if not name or "\x00" in display or display.startswith("~//"):
        return failure
    if not ((parent == ".codex" and ".bak" in name)
            or (parent == ".claude" and (".bak" in name or ".backup" in name))
            or (not parent and name.startswith(".claude.json.backup"))):
        return failure
    folder = home / parent
    try:
        if not stat.S_ISDIR(folder.lstat().st_mode):
            return failure
        info = (folder / name).lstat()
    except OSError:
        return failure
    if not stat.S_ISREG(info.st_mode):
        return failure
    return dict(failure, sizeNowBytes=info.st_size, limitBytes=MAX_TEXT_SCAN_BYTES)

def _file_stat_sig(path: pathlib.Path) -> Optional[Dict[str, int]]:
    try:
        st = path.stat()
        return {"mtimeNs": int(st.st_mtime_ns), "size": int(st.st_size)}
    except OSError:
        return None


def _strip_toml_comment(raw_line: str) -> str:
    in_sq = False
    in_dq = False
    for i, ch in enumerate(raw_line):
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq and (i == 0 or raw_line[i - 1] != "\\"):
            in_dq = not in_dq
        elif ch == "#" and not in_sq and not in_dq:
            return raw_line[:i].strip()
    return raw_line.strip()


def _parse_codex_toml_minimal(text: str) -> Dict[str, Any]:
    """TOML reader for Codex config.toml (uses stdlib tomllib when >=3.11; multiline fallback on 3.9)."""
    parse_error = False
    try:
        import tomllib  # type: ignore[import-not-found]

        loaded = tomllib.loads(text)
        if isinstance(loaded, dict):
            root_kv = {str(k): v for k, v in loaded.items() if isinstance(v, str)}
            raw_mcp = loaded.get("mcp_servers")
            mcp_out: Dict[str, Dict[str, Any]] = {}
            if isinstance(raw_mcp, dict):
                for sname, scfg in raw_mcp.items():
                    if isinstance(scfg, dict):
                        mcp_out[str(sname)] = dict(scfg)
            return {"root": root_kv, "mcpServers": mcp_out, "parseError": False}
    except ImportError:
        _LOG.debug("tomllib unavailable on this Python version; using compatibility parser")
    except Exception as exc:
        _LOG.debug("tomllib parse failed (%s); falling back to line parser", type(exc).__name__)
        parse_error = True

    root_kv = {}
    mcp_servers: Dict[str, Dict[str, Any]] = {}
    section = ""
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = _strip_toml_comment(lines[idx])
        idx += 1
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if "=" not in line:
            parse_error = True
            continue
        k_raw, v_raw = line.split("=", 1)
        key = k_raw.strip().strip('"').strip("'")
        val = v_raw.strip()
        # Support multiline arrays (`args = [\n "a",\n "b"\n]`)
        if val.startswith("[") and not val.endswith("]"):
            buf = [val]
            while idx < len(lines):
                nxt = _strip_toml_comment(lines[idx])
                idx += 1
                if not nxt:
                    continue
                buf.append(nxt)
                if nxt.endswith("]"):
                    break
            val = " ".join(buf)
            if not val.endswith("]"):
                parse_error = True

        parsed_val: Any = val
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            parsed_val = val[1:-1]
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            items: List[str] = []
            if inner:
                for tok in re.findall(r'"([^"\\]*(?:\\.[^"\\]*)*)"|\'([^\']*)\'', inner):
                    items.append(tok[0] if tok[0] else tok[1])
            parsed_val = items
        if not section:
            if isinstance(parsed_val, str):
                root_kv[key] = parsed_val
        elif section.startswith("mcp_servers."):
            parts = section.split(".")
            srv_name = parts[1].strip('"').strip("'") if len(parts) >= 2 else ""
            if srv_name:
                srv = mcp_servers.setdefault(srv_name, {})
                if len(parts) == 2:
                    srv[key] = parsed_val
                elif len(parts) == 3 and parts[2] == "env":
                    env_d = srv.setdefault("env", {})
                    if isinstance(env_d, dict):
                        env_d[key] = parsed_val
    return {"root": root_kv, "mcpServers": mcp_servers, "parseError": parse_error}


def _extract_npx_packages(args: Sequence[str]) -> List[str]:
    """Extract actual npm package specs resolved by `npx` (respecting `-p` / `--package`)."""
    explicit_pkgs: List[str] = []
    positional_pkg = ""
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "--":
            if not explicit_pkgs and i + 1 < n:
                positional_pkg = args[i + 1].strip()
            break
        if a in ("-p", "--package"):
            if i + 1 < n:
                val = args[i + 1].strip()
                if val:
                    explicit_pkgs.append(val)
            i += 2
            continue
        if a.startswith("--package="):
            val = a.split("=", 1)[1].strip()
            if val:
                explicit_pkgs.append(val)
            i += 1
            continue
        if a.startswith("-p="):
            val = a.split("=", 1)[1].strip()
            if val:
                explicit_pkgs.append(val)
            i += 1
            continue
        if a in _NPX_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        positional_pkg = a.strip()
        break
    if explicit_pkgs:
        return explicit_pkgs
    return [positional_pkg] if positional_pkg else []


def _extract_uvx_packages(args: Sequence[str]) -> List[str]:
    """Extract package specs resolved by `uvx` (`--from`, `--with`, or positional package)."""
    from_pkgs: List[str] = []
    with_pkgs: List[str] = []
    positional_pkg = ""
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "--":
            if not from_pkgs and i + 1 < n:
                positional_pkg = args[i + 1].strip()
            break
        if a == "--from":
            if i + 1 < n and args[i + 1].strip():
                from_pkgs.append(args[i + 1].strip())
            i += 2
            continue
        if a.startswith("--from="):
            val = a.split("=", 1)[1].strip()
            if val:
                from_pkgs.append(val)
            i += 1
            continue
        if a == "--with":
            if i + 1 < n and args[i + 1].strip():
                with_pkgs.append(args[i + 1].strip())
            i += 2
            continue
        if a.startswith("--with="):
            val = a.split("=", 1)[1].strip()
            if val:
                with_pkgs.append(val)
            i += 1
            continue
        if a in ("--python", "-p", "--index-url", "--extra-index-url", "--index", "--default-index", "--exclude-newer"):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        positional_pkg = a.strip()
        break
    primary = from_pkgs if from_pkgs else ([positional_pkg] if positional_pkg else [])
    return [*primary, *with_pkgs]


def _is_exact_npx_pin(pkg: str) -> bool:
    return bool(pkg) and not pkg.endswith(("@latest", "@next", "@canary")) and bool(_NPX_PINNED_RE.match(pkg))


def _is_exact_uvx_pin(pkg: str) -> bool:
    return (
        bool(pkg)
        and "*" not in pkg
        and not pkg.endswith(("@latest", "@next", "@canary"))
        and bool(_UVX_PINNED_RE.match(pkg))
    )


def _check_mcp_server_entry(
    *,
    agent_id: str,
    srv_name: str,
    srv_cfg: Mapping[str, Any],
    cfg_path: pathlib.Path,
    home_dir: pathlib.Path,
    workspace_id: str = "",
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    disp = display_path(cfg_path, home_dir)
    fstat = _file_stat_sig(cfg_path)
    raw_cmd = srv_cfg.get("command")
    cmd = raw_cmd.strip() if isinstance(raw_cmd, str) else ""
    raw_args = srv_cfg.get("args")
    args: List[str] = []
    if raw_args is not None:
        if not isinstance(raw_args, list) or any(not isinstance(a, str) for a in raw_args):
            findings.append({
                "findingKey": f"mcp-malformed:{agent_id}:{disp}:{srv_name}",
                "group": "config_security",
                "category": "malformed_mcp",
                "severity": "warn",
                "riskTier": "manual_decision",
                "agent": agent_id,
                "workspaceId": workspace_id,
                "title": f"Malformed MCP args ({agent_id}): {srv_name}",
                "summary": f"{disp} defines non-string or non-list `args` for MCP server '{srv_name}'.",
                "path": str(cfg_path),
                "displayPath": disp,
                "suggestedAction": f"Fix `args` to be a list of strings for '{srv_name}' in {disp}",
                "configHash": _irreversible_digest(f"malformed-args:{srv_name}:{type(raw_args).__name__}"),
                "toctou": {"kind": "file", "path": str(cfg_path), "fileStat": fstat},
            })
        else:
            args = [a.strip() for a in raw_args if a.strip()]
    raw_url = srv_cfg.get("url") or srv_cfg.get("serverUrl") or srv_cfg.get("httpUrl")
    url = raw_url.strip() if isinstance(raw_url, str) else ""

    # 1. Broken local executable or script
    missing_reasons: List[str] = []
    if cmd.startswith("/"):
        try:
            if not pathlib.Path(cmd).exists():
                missing_reasons.append(f"command not found: {display_path(pathlib.Path(cmd), home_dir)}")
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    for a in args:
        if a.startswith("/") and a.lower().endswith(_SCRIPT_SUFFIXES):
            try:
                if not pathlib.Path(a).exists():
                    missing_reasons.append(f"script not found: {display_path(pathlib.Path(a), home_dir)}")
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    if missing_reasons and not (agent_id == "antigravity" and cfg_path.name == "mcp_config.json"):
        findings.append({
            "findingKey": f"mcp-broken:{agent_id}:{disp}:{srv_name}",
            "group": "config_security",
            "category": "broken_mcp",
            "severity": "high",
            "riskTier": "manual_decision",
            "agent": agent_id,
            "workspaceId": workspace_id,
            "title": f"Broken MCP server ({agent_id}): {srv_name}",
            "summary": f"{disp} references missing executable/script: {'; '.join(missing_reasons)}",
            "path": str(cfg_path),
            "displayPath": disp,
            "suggestedAction": f"Repair or remove MCP entry '{srv_name}' in {disp}",
            "configHash": _irreversible_digest(f"broken:{srv_name}:{'|'.join(sorted(missing_reasons))}"),
            "toctou": {"kind": "file", "path": str(cfg_path), "fileStat": fstat},
        })

    # 2. Unpinned npx / uvx package execution
    cmd_base = os.path.basename(cmd).lower() if cmd else ""
    if cmd_base == "npx":
        pkgs = _extract_npx_packages(args)
        unpinned_pkgs = [p for p in pkgs if not _is_exact_npx_pin(p)]
        if unpinned_pkgs:
            pkg_label = ", ".join(unpinned_pkgs)
            first_pkg = unpinned_pkgs[0]
            findings.append({
                "findingKey": f"mcp-unpinned-npx:{agent_id}:{disp}:{srv_name}",
                "group": "config_security",
                "category": "unpinned_mcp",
                "severity": "warn",
                "riskTier": "manual_decision",
                "agent": agent_id,
                "workspaceId": workspace_id,
                "title": f"Unpinned npx MCP ({agent_id}): {srv_name}",
                "summary": f"{disp} launches `{pkg_label}` via npx without an exact pinned version (@x.y.z).",
                "path": str(cfg_path),
                "displayPath": disp,
                "suggestedAction": f"Pin '{first_pkg}' to an exact semver (e.g. {first_pkg}@x.y.z) in {disp}",
                "configHash": _irreversible_digest(f"npx:{srv_name}:{pkg_label}"),
                "evidence": {"runner": "npx", "package": first_pkg, "packages": unpinned_pkgs, "server": srv_name},
                "toctou": {"kind": "file", "path": str(cfg_path), "fileStat": fstat},
            })
    elif cmd_base == "uvx":
        pkgs = _extract_uvx_packages(args)
        unpinned_pkgs = [p for p in pkgs if not _is_exact_uvx_pin(p)]
        if unpinned_pkgs:
            pkg_label = ", ".join(unpinned_pkgs)
            first_pkg = unpinned_pkgs[0]
            findings.append({
                "findingKey": f"mcp-unpinned-uvx:{agent_id}:{disp}:{srv_name}",
                "group": "config_security",
                "category": "unpinned_mcp",
                "severity": "warn",
                "riskTier": "manual_decision",
                "agent": agent_id,
                "workspaceId": workspace_id,
                "title": f"Unpinned uvx MCP ({agent_id}): {srv_name}",
                "summary": f"{disp} launches `{pkg_label}` via uvx without a pinned version (==x.y.z).",
                "path": str(cfg_path),
                "displayPath": disp,
                "suggestedAction": f"Pin '{first_pkg}' with an exact version (e.g. {first_pkg}==x.y.z) in {disp}",
                "configHash": _irreversible_digest(f"uvx:{srv_name}:{pkg_label}"),
                "evidence": {"runner": "uvx", "package": first_pkg, "packages": unpinned_pkgs, "server": srv_name},
                "toctou": {"kind": "file", "path": str(cfg_path), "fileStat": fstat},
            })

    # 3. Remote MCP endpoint check (never persist URL path/query/userinfo — digest only!)
    if url:
        try:
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()
            scheme = (parsed.scheme or "").lower()
            port = parsed.port
        except ValueError:
            findings.append({
                "findingKey": f"mcp-malformed-url:{agent_id}:{disp}:{srv_name}",
                "group": "config_security",
                "category": "malformed_mcp",
                "severity": "warn",
                "riskTier": "manual_decision",
                "agent": agent_id,
                "workspaceId": workspace_id,
                "title": f"Malformed MCP URL ({agent_id}): {srv_name}",
                "summary": f"{disp} defines an unparseable URL for MCP server '{srv_name}'.",
                "path": str(cfg_path),
                "displayPath": disp,
                "suggestedAction": f"Fix the malformed MCP URL for '{srv_name}' in {disp}",
                "configHash": _irreversible_digest(f"malformed-url:{srv_name}:{url}"),
                "toctou": {"kind": "file", "path": str(cfg_path), "fileStat": fstat},
            })
            return findings

        is_loopback = host in ("127.0.0.1", "localhost", "::1")
        origin_only = f"{scheme}://{host}{f':{port}' if port else ''}"
        has_path = bool(parsed.path and parsed.path not in ("", "/"))
        origin_disp = f"{origin_only} (path omitted)" if has_path else origin_only
        url_digest = _irreversible_digest(url)
        if scheme == "http" and not is_loopback:
            findings.append({
                "findingKey": f"mcp-remote-http:{agent_id}:{disp}:{srv_name}",
                "group": "config_security",
                "category": "remote_mcp",
                "severity": "high",
                "riskTier": "manual_decision",
                "agent": agent_id,
                "workspaceId": workspace_id,
                "title": f"Plaintext remote MCP ({agent_id}): {srv_name}",
                "summary": f"{disp} connects to remote MCP `{origin_disp}` over unencrypted HTTP (url digest {url_digest}).",
                "path": str(cfg_path),
                "displayPath": disp,
                "suggestedAction": f"Switch '{srv_name}' to HTTPS or loopback transport in {disp}",
                "configHash": _irreversible_digest(f"remote-http:{srv_name}:{url_digest}"),
                "evidence": {"transport": "http", "host": host, "server": srv_name, "urlDigest": url_digest},
                "toctou": {"kind": "file", "path": str(cfg_path), "fileStat": fstat},
            })
        elif scheme == "https" and not is_loopback:
            findings.append({
                "findingKey": f"mcp-remote-https:{agent_id}:{disp}:{srv_name}",
                "group": "config_security",
                "category": "remote_mcp",
                "severity": "warn",
                "riskTier": "manual_decision",
                "agent": agent_id,
                "workspaceId": workspace_id,
                "title": f"Unpinned remote MCP ({agent_id}): {srv_name}",
                "summary": f"{disp} delegates tools to remote MCP server `{origin_disp}` (url digest {url_digest}; tool definitions can drift remotely).",
                "path": str(cfg_path),
                "displayPath": disp,
                "suggestedAction": f"Review trust boundary for remote MCP '{srv_name}' in {disp} or suppress if intentionally trusted",
                "configHash": _irreversible_digest(f"remote-https:{srv_name}:{url_digest}"),
                "evidence": {"transport": "https", "host": host, "server": srv_name, "urlDigest": url_digest},
                "toctou": {"kind": "file", "path": str(cfg_path), "fileStat": fstat},
            })

    return findings


def scan_multi_agent_configs(
    home_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    global_agents_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    settings: Optional[LensSettings] = None,
    scan_failures: Optional[List[Dict[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """Scan Claude Code, Codex, Antigravity, and Pi configs for MCP, secrets, hooks, perms, hidden Unicode."""
    _ = settings
    findings: List[Dict[str, Any]] = []
    seen_real_files: Set[str] = set()

    def _rec_cfg_failure(disp_path: str, err: str) -> None:
        if scan_failures is not None:
            scan_failures.append({
                "scope": "config_parse",
                "keyPrefix": "",
                "displayPath": disp_path,
                "repoRoot": "",
                "error": err,
            })

    # 1. Multi-agent JSON MCP configs
    mcp_json_candidates: List[Tuple[str, pathlib.Path, str]] = [
        ("antigravity", gemini_dir / "config" / "mcp_config.json", ""),
        ("antigravity", gemini_dir / "antigravity" / "mcp_config.json", ""),
        ("claude", home_dir / ".claude.json", ""),
        ("claude", home_dir / ".claude" / "settings.json", ""),
        ("pi", home_dir / ".pi" / "mcp.json", ""),
        ("pi", home_dir / ".pi" / "agent" / "mcp.json", ""),
        ("pi", home_dir / ".pi" / "settings.json", ""),
        ("pi", home_dir / ".pi" / "agent" / "settings.json", ""),
    ]
    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        ws_id = str(ws.get("id") or "")
        mcp_json_candidates.extend([
            ("claude", wp / ".mcp.json", ws_id),
            ("claude", wp / ".claude" / "settings.json", ws_id),
            ("claude", wp / ".claude" / "settings.local.json", ws_id),
            ("pi", wp / ".pi" / "mcp.json", ws_id),
        ])

    seen_mcp: Set[Tuple[str, str]] = set()
    for agent_id, cfg_path, ws_id in mcp_json_candidates:
        try:
            present = cfg_path.exists() or cfg_path.is_symlink()
        except OSError:
            _rec_cfg_failure(display_path(cfg_path, home_dir), "config_stat_failed")
            continue
        if not present:
            continue
        try:
            if not cfg_path.is_file():
                _rec_cfg_failure(display_path(cfg_path, home_dir), "config_not_regular_file")
                continue
        except OSError:
            _rec_cfg_failure(display_path(cfg_path, home_dir), "config_stat_failed")
            continue
        data = safe_load_json(cfg_path)
        if not isinstance(data, dict):
            _rec_cfg_failure(display_path(cfg_path, home_dir), "json_parse_or_read_failed")
            continue
        servers = data.get("mcpServers")
        if isinstance(servers, dict):
            for srv_name in sorted(servers):
                srv_cfg = servers[srv_name]
                if not isinstance(srv_cfg, dict):
                    continue
                k = (os.path.realpath(str(cfg_path)), srv_name)
                if k in seen_mcp:
                    continue
                seen_mcp.add(k)
                findings.extend(
                    _check_mcp_server_entry(
                        agent_id=agent_id,
                        srv_name=srv_name,
                        srv_cfg=srv_cfg,
                        cfg_path=cfg_path,
                        home_dir=home_dir,
                        workspace_id=ws_id,
                    )
                )

        # Check Claude overly broad wildcard permissions
        if agent_id == "claude":
            perms = data.get("permissions")
            allow_list = perms.get("allow") if isinstance(perms, dict) else None
            if isinstance(allow_list, list):
                wildcards = sorted({str(x).strip() for x in allow_list if isinstance(x, str) and _WILDCARD_GRANT_RE.match(x.strip())})
                if wildcards:
                    disp = display_path(cfg_path, home_dir)
                    findings.append({
                        "findingKey": f"perm-wildcard:claude:{disp}",
                        "group": "config_security",
                        "category": "broad_permission",
                        "severity": "warn",
                        "riskTier": "manual_decision",
                        "agent": "claude",
                        "workspaceId": ws_id,
                        "title": f"Wildcard tool permission in {disp}",
                        "summary": f"Grants unrestricted tool wildcards: {', '.join(wildcards)}",
                        "path": str(cfg_path),
                        "displayPath": disp,
                        "suggestedAction": f"Narrow wildcard permissions ({', '.join(wildcards)}) in {disp}",
                        "configHash": _irreversible_digest("wild:" + "|".join(wildcards)),
                        "evidence": {"wildcards": wildcards},
                        "toctou": {"kind": "file", "path": str(cfg_path), "fileStat": _file_stat_sig(cfg_path)},
                    })

    # 2. Codex TOML config (MCP servers + approval/sandbox posture)
    codex_toml = home_dir / ".codex" / "config.toml"
    codex_present = False
    try:
        codex_present = codex_toml.exists() or codex_toml.is_symlink()
    except OSError:
        _rec_cfg_failure(display_path(codex_toml, home_dir), "toml_stat_failed")
    if codex_present:
        toml_text = _read_bounded_text(codex_toml)
        if toml_text is None:
            _rec_cfg_failure(display_path(codex_toml, home_dir), "toml_read_failed")
        else:
            parsed_toml = _parse_codex_toml_minimal(toml_text)
            if parsed_toml.get("parseError"):
                _rec_cfg_failure(display_path(codex_toml, home_dir), "toml_parse_failed")
            for srv_name in sorted(parsed_toml["mcpServers"]):
                srv_cfg = parsed_toml["mcpServers"][srv_name]
                findings.extend(
                    _check_mcp_server_entry(
                        agent_id="codex",
                        srv_name=srv_name,
                        srv_cfg=srv_cfg,
                        cfg_path=codex_toml,
                        home_dir=home_dir,
                    )
                )
            root_kv = parsed_toml["root"]
            broad_flags: List[str] = []
            if root_kv.get("approval_policy") == "never":
                broad_flags.append("approval_policy=never")
            if root_kv.get("sandbox_mode") == "danger-full-access":
                broad_flags.append("sandbox_mode=danger-full-access")
            if broad_flags:
                disp = display_path(codex_toml, home_dir)
                findings.append({
                    "findingKey": f"perm-broad:codex:{disp}",
                    "group": "config_security",
                    "category": "broad_permission",
                    "severity": "warn",
                    "riskTier": "manual_decision",
                    "agent": "codex",
                    "workspaceId": "",
                    "title": f"Broad execution posture in {disp}",
                    "summary": f"Codex global config enables {', '.join(broad_flags)}.",
                    "path": str(codex_toml),
                    "displayPath": disp,
                    "suggestedAction": f"Tighten approval_policy/sandbox_mode in {disp} if full auto-approval is not needed",
                    "configHash": _irreversible_digest("codex-broad:" + "|".join(broad_flags)),
                    "evidence": {"flags": broad_flags},
                    "toctou": {"kind": "file", "path": str(codex_toml), "fileStat": _file_stat_sig(codex_toml)},
                })

    # 3. Hooks across all agents (broken script path or high-risk command)
    hook_targets: List[Tuple[Optional[pathlib.Path], str]] = [(None, "")] + [
        (pathlib.Path(ws["fullPath"]), str(ws.get("id") or "")) for ws in workspaces
    ]
    seen_hooks: Set[Tuple[str, str]] = set()
    for ws_p, ws_id in hook_targets:
        for hk in scan_configured_hooks(home_dir, gemini_dir, ws_p):
            fp = str(hk.get("filePath") or "")
            cmd = str(hk.get("command") or "")
            hk_sig = (fp, cmd)
            if not fp or not cmd or hk_sig in seen_hooks:
                continue
            seen_hooks.add(hk_sig)
            risk = analyze_command_risk(cmd)
            highest_risk = str(risk.get("highestRisk") or "")
            danger_count = int(risk.get("dangerCount") or 0)
            if highest_risk == "danger" or danger_count > 0:
                disp = display_path(pathlib.Path(fp), home_dir)
                reason_codes = sorted({
                    str(seg.get("reasonCode") or "")
                    for seg in (risk.get("segments") or ())
                    if isinstance(seg, dict) and seg.get("classification") == "danger" and seg.get("reasonCode")
                })
                findings.append({
                    "findingKey": f"hook-risk:{hk.get('agent') or 'agent'}:{disp}:{_irreversible_digest(cmd)[:12]}",
                    "group": "config_security",
                    "category": "high_risk_hook",
                    "severity": "high",
                    "riskTier": "manual_decision",
                    "agent": str(hk.get("agent") or "agent"),
                    "workspaceId": ws_id,
                    "title": f"High-risk hook command in {disp}",
                    "summary": f"Hook `{hk.get('name') or hk.get('eventName')}` classified as `{highest_risk or 'danger'}` ({', '.join(reason_codes) or 'dangerous_command'}).",
                    "path": fp,
                    "displayPath": disp,
                    "suggestedAction": f"Inspect and tighten hook command in {disp}",
                    "configHash": _irreversible_digest(f"{fp}:{','.join(reason_codes)}:{len(cmd)}"),
                    "evidence": {"event": hk.get("eventName"), "highestRisk": highest_risk or "danger", "reasonCodes": reason_codes},
                    "toctou": {"kind": "file", "path": fp, "fileStat": _file_stat_sig(pathlib.Path(fp))},
                })

    # 4. O(N) Secret scan across multi-agent config & backup files (NEVER stores plaintext!)
    secret_scan_files: List[Tuple[str, pathlib.Path, str]] = [
        ("claude", home_dir / ".claude" / "settings.json", ""),
        ("claude", home_dir / ".claude" / "settings.local.json", ""),
        ("claude", home_dir / ".claude.json", ""),
        ("codex", home_dir / ".codex" / "config.toml", ""),
        ("codex", home_dir / ".codex" / "hooks.json", ""),
        ("antigravity", gemini_dir / "settings.json", ""),
        ("antigravity", gemini_dir / "config" / "config.json", ""),
        ("antigravity", gemini_dir / "config" / "mcp_config.json", ""),
        ("antigravity", gemini_dir / "antigravity" / "mcp_config.json", ""),
        ("antigravity", global_agents_dir / "hooks.json", ""),
        ("pi", home_dir / ".pi" / "settings.json", ""),
        ("pi", home_dir / ".pi" / "agent" / "settings.json", ""),
        ("pi", home_dir / ".pi" / "mcp.json", ""),
        ("pi", home_dir / ".pi" / "agent" / "mcp.json", ""),
    ]
    # Also scan backup files in ~/.claude and ~/.codex and home root .claude.json.backup*
    for pat_dir, pat_glob, ag in (
        (home_dir, ".claude.json.backup*", "claude"),
        (home_dir / ".claude", "*.bak*", "claude"),
        (home_dir / ".claude", "*.backup*", "claude"),
        (home_dir / ".codex", "*.bak*", "codex"),
    ):
        try:
            if pat_dir.is_dir():
                for cand in sorted(pat_dir.glob(pat_glob), key=lambda x: x.name):
                    if cand.is_file():
                        secret_scan_files.append((ag, cand, ""))
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        ws_id = str(ws.get("id") or "")
        secret_scan_files.extend([
            ("claude", wp / ".claude" / "settings.json", ws_id),
            ("claude", wp / ".claude" / "settings.local.json", ws_id),
            ("claude", wp / ".mcp.json", ws_id),
            ("antigravity", wp / ".gemini" / "settings.json", ws_id),
            ("codex", wp / ".codex" / "hooks.json", ws_id),
            ("antigravity", wp / ".agents" / "hooks.json", ws_id),
        ])

    for agent_id, cf, ws_id in secret_scan_files:
        try:
            if not (cf.exists() or cf.is_symlink()):
                continue
            if not cf.is_file():
                continue
            rp = os.path.realpath(str(cf))
        except OSError:
            _rec_cfg_failure(display_path(cf, home_dir), "file_stat_failed")
            continue
        if rp in seen_real_files:
            continue
        seen_real_files.add(rp)
        text = _read_bounded_text(cf)
        if text is None:
            _rec_cfg_failure(display_path(cf, home_dir), _read_failure(cf))
            continue
        if not text:
            continue
        sec_hits = scan_text_for_secrets_linear(text)
        if sec_hits:
            disp = display_path(cf, home_dir)
            types = sorted({h["secretType"] for h in sec_hits})
            lines = sorted({int(h["line"]) for h in sec_hits})
            digests = sorted({str(h["digest"]) for h in sec_hits})
            findings.append({
                "findingKey": f"secret-exposure:{disp}",
                "group": "config_security",
                "category": "plaintext_secret",
                "severity": "high",
                "riskTier": "manual_decision",
                "agent": agent_id,
                "workspaceId": ws_id,
                "title": f"Plaintext credential detected in {disp}",
                "summary": f"Found {len(sec_hits)} credential match(es) ({', '.join(types)}) at line(s) {', '.join(str(x) for x in lines[:6])}. Values omitted; digests only.",
                "path": str(cf),
                "displayPath": disp,
                "line": lines[0],
                "suggestedAction": f"Move secrets in {disp} to environment variables or OS keychain and rotate exposed credentials",
                "configHash": _irreversible_digest("|".join(digests)),
                "evidence": {
                    "matchCount": len(sec_hits),
                    "matches": sec_hits[:10],
                },
                "toctou": {"kind": "file", "path": str(cf), "fileStat": _file_stat_sig(cf)},
            })

    # 5. O(N) Hidden Unicode scan across global and workspace instruction / skill docs
    doc_candidates: List[Tuple[pathlib.Path, str]] = [
        (home_dir / ".claude" / "CLAUDE.md", ""),
        (home_dir / ".codex" / "AGENTS.md", ""),
        (gemini_dir / "GEMINI.md", ""),
        (home_dir / ".pi" / "AGENTS.md", ""),
        (home_dir / ".pi" / "agent" / "AGENTS.md", ""),
    ]
    for skill_root in (global_agents_dir / "skills", home_dir / ".claude" / "skills", home_dir / ".codex" / "skills", home_dir / ".pi" / "skills"):
        try:
            if skill_root.is_dir():
                for ch in sorted(skill_root.iterdir(), key=lambda x: x.name):
                    sk = ch / "SKILL.md"
                    if sk.is_file():
                        doc_candidates.append((sk, ""))
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        ws_id = str(ws.get("id") or "")
        for rel in ("AGENTS.md", "AGENTS.override.md", "CLAUDE.md", ".claude/CLAUDE.md", "GEMINI.md"):
            p = wp / rel
            if p.is_file():
                doc_candidates.append((p, ws_id))
        for rdir in (wp / ".agents" / "rules", wp / ".claude" / "rules"):
            try:
                if rdir.is_dir():
                    for md in sorted(rdir.glob("*.md"), key=lambda x: x.name):
                        if md.is_file():
                            doc_candidates.append((md, ws_id))
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        for sk_parent in (wp / ".agents" / "skills", wp / ".claude" / "skills"):
            try:
                if sk_parent.is_dir():
                    for ch in sorted(sk_parent.iterdir(), key=lambda x: x.name):
                        sk = ch / "SKILL.md"
                        if sk.is_file():
                            doc_candidates.append((sk, ws_id))
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    seen_unicode_docs: Set[str] = set()
    for doc_p, ws_id in doc_candidates:
        try:
            if not (doc_p.exists() or doc_p.is_symlink()):
                continue
            if not doc_p.is_file():
                continue
            rp = os.path.realpath(str(doc_p))
        except OSError:
            _rec_cfg_failure(display_path(doc_p, home_dir), "file_stat_failed")
            continue
        if rp in seen_unicode_docs:
            continue
        seen_unicode_docs.add(rp)
        text = _read_bounded_text(doc_p)
        if text is None:
            _rec_cfg_failure(display_path(doc_p, home_dir), _read_failure(doc_p))
            continue
        if not text:
            continue
        uni = scan_text_for_hidden_unicode(text)
        if uni["totalCount"] > 0:
            disp = display_path(doc_p, home_dir)
            cls_str = ", ".join(uni["classes"])
            first_line = uni["samples"][0]["line"] if uni["samples"] else 1
            sig_src = "|".join(f"{s['line']}:{s['codepoint']}" for s in uni["samples"])
            findings.append({
                "findingKey": f"hidden-unicode:{disp}",
                "group": "config_security",
                "category": "hidden_unicode",
                "severity": "high",
                "riskTier": "manual_decision",
                "agent": "multi",
                "workspaceId": ws_id,
                "title": f"Hidden Unicode characters in {disp}",
                "summary": f"Detected {uni['totalCount']} hidden character(s) ({cls_str}), starting at line {first_line}.",
                "path": str(doc_p),
                "displayPath": disp,
                "line": first_line,
                "suggestedAction": f"Inspect and strip hidden {cls_str} characters from {disp}",
                "configHash": _irreversible_digest(f"uni:{uni['totalCount']}:{cls_str}:{sig_src}"),
                "evidence": uni,
                "toctou": {"kind": "file", "path": str(doc_p), "fileStat": _file_stat_sig(doc_p)},
            })

    # 6. Additional broken symlinks under ~/.codex/tmp/arg0 and ~/.pi
    for extra_root in (home_dir / ".codex" / "tmp" / "arg0", home_dir / ".pi" / "skills"):
        try:
            if not extra_root.is_dir():
                continue
            broken_paths = collect_dangling_symlinks(extra_root)
            if broken_paths:
                disp = display_path(extra_root, home_dir)
                broken_digest = _irreversible_digest("|".join(broken_paths))
                findings.append({
                    "findingKey": f"dangling-symlink-cluster:{disp}",
                    "group": "config_security",
                    "category": "dangling_symlink",
                    "severity": "warn",
                    "riskTier": "low_risk",
                    "actionKind": "symlink_cleanup",
                    "agent": "codex" if ".codex" in disp else "pi",
                    "workspaceId": "",
                    "title": f"{len(broken_paths)} broken symlink(s) under {disp}",
                    "summary": f"Found {len(broken_paths)} dangling symlink(s) pointing to removed targets under {disp}.",
                    "path": str(extra_root),
                    "displayPath": disp,
                    "suggestedAction": f"Remove dangling symlinks under {disp}",
                    "configHash": _irreversible_digest(f"broken-links:{len(broken_paths)}:{broken_digest}"),
                    "evidence": {"count": len(broken_paths), "samples": [display_path(pathlib.Path(x), home_dir) for x in broken_paths[:5]]},
                    "toctou": {
                        "kind": "dangling_symlinks",
                        "path": str(extra_root),
                        "brokenCount": len(broken_paths),
                        "brokenDigest": broken_digest,
                    },
                })
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    return findings


def collect_dangling_symlinks(root_dir: pathlib.Path) -> List[str]:
    """Deterministically list all broken symlinks (file or dir symlinks) under `root_dir`."""
    broken: List[str] = []
    if not root_dir.is_dir():
        return broken
    for root_s, dirs, files in os.walk(str(root_dir), followlinks=False):
        for name in sorted(dirs) + sorted(files):
            fp = pathlib.Path(root_s) / name
            try:
                if fp.is_symlink() and not fp.exists():
                    broken.append(str(fp))
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return sorted(broken)


def _strip_ref_suffix(token: str) -> str:
    # Strip pytest node id (::TestClass::test_x), line anchor (#L10-L20), or :line
    s = token.strip().strip("'\"(),;:")
    if "::" in s:
        s = s.split("::", 1)[0]
    if "#" in s:
        s = s.split("#", 1)[0]
    if re.search(r":\d+(?:-\d+)?$", s):
        s = re.sub(r":\d+(?:-\d+)?$", "", s)
    return s.rstrip("/")


def _looks_like_repo_path(token: str) -> Optional[str]:
    raw = token.strip()
    if not raw or "://" in raw or raw.startswith(("~/", "/", "-", "$", "@", "<", "{")):
        return None
    if any(ch in raw for ch in ("*", "?", "<", ">", "{", "}", "$", "|", "&&", ";")):
        return None
    # Handle `./scripts/foo.sh --flag` by taking the first token if it starts with ./
    if " " in raw:
        first = raw.split(None, 1)[0]
        if first.startswith("./") and "/" in first[2:]:
            raw = first
        else:
            return None
    cleaned = _strip_ref_suffix(raw)
    if not cleaned or "/" not in cleaned:
        return None
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith(".") and not cleaned.startswith((".harness/", ".agents/", ".claude/", ".codex/", ".gemini/")):
        return None
    low = cleaned.lower()
    _, ext = os.path.splitext(low)
    if ext in _KNOWN_CODE_EXTENSIONS or any(low.startswith(pref.lstrip("./")) for pref in _KNOWN_REPO_PREFIXES):
        return cleaned
    return None


def _extract_doc_broken_refs(doc_path: pathlib.Path, workspace_root: pathlib.Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (broken_backtick_refs, broken_locked_by_refs) for a markdown file."""
    text = _read_bounded_text(doc_path)
    if not text:
        return [], []
    broken_paths: List[Dict[str, Any]] = []
    broken_locked: List[Dict[str, Any]] = []
    seen_paths: Set[Tuple[int, str]] = set()
    seen_locked: Set[Tuple[int, str]] = set()
    in_fence = False

    def _exists_rel(rel_p: str) -> bool:
        try:
            if (workspace_root / rel_p).exists():
                return True
            if (doc_path.parent / rel_p).exists():
                return True
        except OSError:
            return False
        return False

    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        # 1. Explicit `Locked by` guardrail check
        ml = _LOCKED_BY_LINE_RE.search(line)
        if ml:
            tail = ml.group(1)
            candidates: List[str] = []
            for bt in _BACKTICK_SPAN_RE.findall(tail):
                if (c := _looks_like_repo_path(bt)) is not None:
                    candidates.append(c)
            if not candidates:
                for tok in re.split(r"[\s,]+", tail):
                    if (c := _looks_like_repo_path(tok)) is not None:
                        candidates.append(c)
            for cand in candidates:
                if not _exists_rel(cand) and (lineno, cand) not in seen_locked:
                    seen_locked.add((lineno, cand))
                    broken_locked.append({"line": lineno, "target": cand})

        # 2. General backtick repo path check
        for bt in _BACKTICK_SPAN_RE.findall(line):
            cand = _looks_like_repo_path(bt)
            if not cand:
                continue
            if (lineno, cand) in seen_locked:
                continue
            if not _exists_rel(cand) and (lineno, cand) not in seen_paths:
                seen_paths.add((lineno, cand))
                broken_paths.append({"line": lineno, "target": cand})

    return broken_paths, broken_locked


def scan_static_rule_governance(
    home_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    global_agents_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
) -> List[Dict[str, Any]]:
    """Scan cross-agent rule/skill duplication, broken doc backtick paths, and broken Locked-by guardrails."""
    findings: List[Dict[str, Any]] = []

    # 1. Cross-agent global rule duplication (independent non-symlinked copies)
    global_rules = [
        ("claude", home_dir / ".claude" / "CLAUDE.md"),
        ("codex", home_dir / ".codex" / "AGENTS.md"),
        ("antigravity", gemini_dir / "GEMINI.md"),
        ("pi", home_dir / ".pi" / "AGENTS.md"),
        ("pi", home_dir / ".pi" / "agent" / "AGENTS.md"),
    ]
    real_groups: Dict[str, List[Tuple[str, pathlib.Path, str]]] = {}
    for ag, rp_cand in global_rules:
        if not rp_cand.is_file():
            continue
        text = _read_bounded_text(rp_cand)
        if text is None or not text.strip():
            continue
        real_p = os.path.realpath(str(rp_cand))
        real_groups.setdefault(real_p, []).append((ag, rp_cand, text))

    if len(real_groups) >= 2:
        distinct_items = [(entries[0][0], entries[0][1], entries[0][2]) for entries in real_groups.values()]
        hashes = {hashlib.sha256(t.strip().encode("utf-8")).hexdigest()[:12] for _, _, t in distinct_items}
        paths_disp = sorted(display_path(p, home_dir) for _, p, _ in distinct_items)
        all_identical = len(hashes) == 1
        findings.append({
            "findingKey": "rule-dup:global-rules",
            "group": "rules_governance",
            "category": "cross_agent_rule_duplication",
            "severity": "warn",
            "riskTier": "manual_decision",
            "agent": "multi",
            "workspaceId": "",
            "title": f"{len(distinct_items)} separate global rule files ({'identical copies' if all_identical else 'diverging copies'})",
            "summary": f"Independent global instruction files maintained separately: {', '.join(paths_disp)}.",
            "path": str(distinct_items[0][1]),
            "displayPath": paths_disp[0],
            "suggestedAction": "Consolidate to a single canonical global rule file and symlink secondary agent entrypoints",
            "configHash": _irreversible_digest("|".join(paths_disp) + ":" + "|".join(sorted(hashes))),
            "evidence": {"paths": paths_disp, "identical": all_identical, "distinctCount": len(distinct_items)},
            "toctou": {"kind": "file", "path": str(distinct_items[0][1]), "fileStat": _file_stat_sig(distinct_items[0][1])},
        })

    # 2. Cross-agent duplicate skill mounts (same slug mounted under multiple agent roots with distinct realpaths)
    skill_roots = [
        ("antigravity", global_agents_dir / "skills"),
        ("claude", home_dir / ".claude" / "skills"),
        ("codex", home_dir / ".codex" / "skills"),
        ("pi", home_dir / ".pi" / "skills"),
    ]
    slug_map: Dict[str, List[Tuple[str, str, str]]] = {}
    for ag, sroot in skill_roots:
        try:
            if not sroot.is_dir():
                continue
            for entry in sorted(sroot.iterdir(), key=lambda x: x.name):
                if entry.name.startswith("."):
                    continue
                try:
                    sk = entry.resolve() / "SKILL.md"
                    if sk.is_file():
                        slug_map.setdefault(entry.name, []).append((ag, display_path(entry, home_dir), os.path.realpath(str(entry))))
                except OSError:
                    continue
        except OSError:
            continue
    for slug in sorted(slug_map):
        mounts = slug_map[slug]
        distinct_reals = {m[2] for m in mounts}
        if len(distinct_reals) >= 2:
            paths_disp = sorted({m[1] for m in mounts})
            findings.append({
                "findingKey": f"skill-dup:global:{slug}",
                "group": "rules_governance",
                "category": "cross_agent_duplicate_mount",
                "severity": "warn",
                "riskTier": "manual_decision",
                "agent": "multi",
                "workspaceId": "",
                "title": f"Cross-agent duplicate skill mount: {slug}",
                "summary": f"Skill '{slug}' points to {len(distinct_reals)} distinct copies across {', '.join(paths_disp)}.",
                "path": mounts[0][2],
                "displayPath": paths_disp[0],
                "suggestedAction": f"Unify '{slug}' to one canonical copy across agents in Config -> Skills",
                "configHash": _irreversible_digest(f"dup-skill:{slug}:{'|'.join(sorted(distinct_reals))}"),
                "evidence": {"slug": slug, "mounts": paths_disp},
                "toctou": {"kind": "file", "path": os.path.join(mounts[0][2], "SKILL.md"), "fileStat": _file_stat_sig(pathlib.Path(mounts[0][2]) / "SKILL.md")},
            })

    # 3. Workspace rule & doc static drift (backtick paths, Locked by guardrails, bloat)
    for ws in sorted(workspaces, key=lambda w: str(w.get("fullPath") or "")):
        wp = pathlib.Path(ws["fullPath"])
        ws_id = str(ws.get("id") or "")
        ws_label = str(ws.get("label") or wp.name)
        if not wp.is_dir():
            continue

        rule_files: List[pathlib.Path] = []
        for rel in ("AGENTS.md", "AGENTS.override.md", "CLAUDE.md", ".claude/CLAUDE.md", "GEMINI.md"):
            p = wp / rel
            if p.is_file():
                rule_files.append(p)
        for rdir in (wp / ".agents" / "rules", wp / ".claude" / "rules"):
            try:
                if rdir.is_dir():
                    rule_files.extend(sorted((m for m in rdir.glob("*.md") if m.is_file()), key=lambda x: x.name))
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        doc_files: List[pathlib.Path] = list(rule_files)
        docs_dir = wp / "docs"
        try:
            if docs_dir.is_dir():
                for md in sorted(docs_dir.rglob("*.md"), key=lambda x: str(x))[:40]:
                    if md.is_file():
                        doc_files.append(md)
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

        seen_doc_real: Set[str] = set()
        for doc_p in doc_files:
            try:
                rp = os.path.realpath(str(doc_p))
            except OSError:
                continue
            if rp in seen_doc_real:
                continue
            seen_doc_real.add(rp)
            disp = display_path(doc_p, home_dir)
            broken_paths, broken_locked = _extract_doc_broken_refs(doc_p, wp)
            fstat = _file_stat_sig(doc_p)

            if broken_locked:
                targets = [f"L{r['line']}: `{r['target']}`" for r in broken_locked[:6]]
                findings.append({
                    "findingKey": f"locked-by-broken:{ws_id}:{disp}",
                    "group": "rules_governance",
                    "category": "broken_locked_by_guardrail",
                    "severity": "high",
                    "riskTier": "manual_decision",
                    "agent": "multi",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"Broken Locked-by guardrail reference in {doc_p.name} ({ws_label})",
                    "summary": f"{disp} cites missing guardrail script/test(s): {', '.join(targets)}.",
                    "path": str(doc_p),
                    "displayPath": disp,
                    "line": broken_locked[0]["line"],
                    "suggestedAction": f"Restore missing guardrail test/script or update Locked-by anchor in {disp}",
                    "configHash": _irreversible_digest("|".join(sorted(r["target"] for r in broken_locked))),
                    "evidence": {"brokenLockedBy": broken_locked[:10]},
                    "toctou": {"kind": "file", "path": str(doc_p), "fileStat": fstat},
                })

            if broken_paths:
                targets = [f"L{r['line']}: `{r['target']}`" for r in broken_paths[:6]]
                findings.append({
                    "findingKey": f"doc-broken-path:{ws_id}:{disp}",
                    "group": "rules_governance",
                    "category": "doc_broken_path",
                    "severity": "warn",
                    "riskTier": "manual_decision",
                    "agent": "multi",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"{len(broken_paths)} broken path ref(s) in {doc_p.name} ({ws_label})",
                    "summary": f"{disp} references nonexistent repo path(s): {', '.join(targets)}.",
                    "path": str(doc_p),
                    "displayPath": disp,
                    "line": broken_paths[0]["line"],
                    "suggestedAction": f"Update or remove stale path references in {disp}",
                    "configHash": _irreversible_digest("|".join(sorted(r["target"] for r in broken_paths))),
                    "evidence": {"brokenPaths": broken_paths[:15]},
                    "toctou": {"kind": "file", "path": str(doc_p), "fileStat": fstat},
                })

            # Always-on rule bloat check (only on always-on rule files, not general docs/)
            if doc_p in rule_files:
                lcnt = line_count(doc_p)
                toks = estimate_tokens(doc_p)
                if lcnt >= DEFAULT_RULE_LINE_THRESHOLD or toks >= DEFAULT_RULE_TOKEN_THRESHOLD:
                    findings.append({
                        "findingKey": f"rule-bloat:{ws_id}:{disp}",
                        "group": "rules_governance",
                        "category": "rule_bloat",
                        "severity": "warn",
                        "riskTier": "manual_decision",
                        "agent": "multi",
                        "workspaceId": ws_id,
                        "workspaceLabel": ws_label,
                        "title": f"Bloated always-on rule: {doc_p.name} ({ws_label})",
                        "summary": f"{disp} is {lcnt} lines (~{toks} tokens/turn) loaded on every turn.",
                        "path": str(doc_p),
                        "displayPath": disp,
                        "suggestedAction": f"Trim {disp} by moving enforceable rules to tests/linters and deep guides to on-demand skills",
                        "configHash": _irreversible_digest(f"bloat:{lcnt // 25}:{toks // 250}"),
                        "evidence": {"lines": lcnt, "estimatedTokens": toks},
                        "toctou": {"kind": "file", "path": str(doc_p), "fileStat": fstat},
                    })

    findings.extend(scan_workspace_artifact_contracts(home_dir, gemini_dir, workspaces))
    return findings


_CLAUDE_INCLUDE_AGENTS_RE = re.compile(r"(?m)(?:^|\s)@(?:\./|\.\./)?AGENTS\.md(?:\s|$)")
_CODEX_SKIP_SUBDIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "target",
    "__pycache__",
    ".agent-artifacts",
})


def _claude_allows_both_instruction_files(home_dir: pathlib.Path, workspace_root: pathlib.Path) -> bool:
    """Return True if Claude settings explicitly opt into `claude-md-and-agents-md`."""
    candidates = (
        workspace_root / ".claude" / "settings.local.json",
        workspace_root / ".claude" / "settings.json",
        home_dir / ".claude" / "settings.local.json",
        home_dir / ".claude" / "settings.json",
    )
    for cfg_path in candidates:
        data = safe_load_json(cfg_path)
        if not isinstance(data, dict):
            continue
        if str(data.get("instructionFiles") or "").strip().lower() == "claude-md-and-agents-md":
            return True
        pcfg = data.get("pluginConfigs")
        if isinstance(pcfg, dict):
            entry = pcfg.get("cc-plugin-agents-md@builtin")
            if isinstance(entry, dict):
                opts = entry.get("options")
                if isinstance(opts, dict) and str(opts.get("instructionFiles") or "").strip().lower() == "claude-md-and-agents-md":
                    return True
    return False


def _codex_pick_dir_doc(directory: pathlib.Path) -> Optional[Tuple[pathlib.Path, int]]:
    """Pick Codex's single active instruction doc in `directory` (`AGENTS.override.md` > `AGENTS.md`)."""
    for fname in ("AGENTS.override.md", "AGENTS.md"):
        cand = directory / fname
        try:
            if cand.is_file():
                sz = int(cand.stat().st_size)
                if sz > 0:
                    return cand, sz
        except OSError:
            continue
    return None


def _max_nested_codex_doc_chain(workspace_root: pathlib.Path, *, max_depth: int = 4) -> List[Tuple[pathlib.Path, int]]:
    """Find the heaviest root-to-leaf nested `AGENTS(.override).md` chain strictly below `workspace_root`."""
    best_chain: List[Tuple[pathlib.Path, int]] = []
    best_bytes = 0

    def _walk(cur: pathlib.Path, depth: int, acc: List[Tuple[pathlib.Path, int]], acc_bytes: int) -> None:
        nonlocal best_chain, best_bytes
        if depth > max_depth:
            return
        try:
            children = sorted(cur.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for ch in children:
            if ch.name in _CODEX_SKIP_SUBDIRS or ch.name.startswith("."):
                continue
            try:
                if ch.is_symlink() or not ch.is_dir():
                    continue
            except OSError:
                continue
            picked = _codex_pick_dir_doc(ch)
            next_acc = [*acc, picked] if picked is not None else acc
            next_bytes = acc_bytes + (picked[1] if picked is not None else 0)
            if next_bytes > best_bytes:
                best_bytes = next_bytes
                best_chain = list(next_acc)
            if depth < max_depth:
                _walk(ch, depth + 1, next_acc, next_bytes)

    _walk(workspace_root, 1, [], 0)
    return best_chain


def scan_workspace_artifact_contracts(
    home_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
) -> List[Dict[str, Any]]:
    """Strictly read-only checks for `.agent-artifacts/` integrity, `AGENTS.md` byte budgets, and Claude shadowing."""
    _ = gemini_dir
    from ..workspace_artifacts import ARTIFACT_DIR_NAME, discover_workspace_artifacts

    findings: List[Dict[str, Any]] = []
    global_codex_doc = _codex_pick_dir_doc(home_dir / ".codex")

    for ws in sorted(workspaces, key=lambda w: str(w.get("fullPath") or "")):
        wp = pathlib.Path(ws["fullPath"])
        ws_id = str(ws.get("id") or "")
        ws_label = str(ws.get("label") or wp.name)
        if not wp.is_dir():
            continue

        # 1. `.agent-artifacts/` contract health (read-only O_NOFOLLOW parser)
        art_path = wp / ARTIFACT_DIR_NAME
        art_exists = False
        try:
            os.lstat(str(art_path))
            art_exists = True
        except OSError:
            art_exists = False

        if art_exists:
            disc = discover_workspace_artifacts(wp, home_dir=home_dir)
            diag = disc.get("diagnostics") if isinstance(disc.get("diagnostics"), dict) else {}

            # 1a. Symlink rejections inside `.agent-artifacts/`
            sym_rejs = list(diag.get("symlinkRejections") or ())
            if sym_rejs:
                disp_art = display_path(art_path, home_dir)
                findings.append({
                    "findingKey": f"artifact-symlink:{ws_id}:{disp_art}",
                    "group": "rules_governance",
                    "category": "workspace_artifact_symlink",
                    "severity": "high",
                    "riskTier": "manual_decision",
                    "agent": "multi",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"Symlink rejected inside {ARTIFACT_DIR_NAME} ({ws_label})",
                    "summary": f"{disp_art} contains symlinked artifact path(s) blocked by O_NOFOLLOW: {', '.join(sym_rejs[:5])}.",
                    "path": str(art_path),
                    "displayPath": disp_art,
                    "suggestedAction": f"Replace symlinked entries inside {disp_art} with regular files/directories",
                    "configHash": _irreversible_digest("art-sym:" + "|".join(sorted(sym_rejs))),
                    "evidence": {"symlinkRejections": sym_rejs[:10]},
                    "toctou": {"kind": "none"},
                })

            # 1b. Malformed `handoffs.jsonl` lines
            malformed_n = int(diag.get("malformedLines") or 0)
            if malformed_n > 0:
                ho_path = art_path / "handoffs.jsonl"
                disp_ho = display_path(ho_path, home_dir)
                details = list(diag.get("malformedDetails") or ())
                first_line = int(details[0].get("line") or 1) if details and isinstance(details[0], dict) else 1
                findings.append({
                    "findingKey": f"artifact-handoffs-malformed:{ws_id}:{disp_ho}",
                    "group": "rules_governance",
                    "category": "workspace_artifact_malformed_handoffs",
                    "severity": "warn",
                    "riskTier": "manual_decision",
                    "agent": "multi",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"Malformed handoffs.jsonl in {ws_label} ({malformed_n} line(s))",
                    "summary": f"{disp_ho} has {malformed_n} malformed JSONL line(s), starting at line {first_line}.",
                    "path": str(ho_path),
                    "displayPath": disp_ho,
                    "line": first_line,
                    "suggestedAction": f"Repair or remove malformed JSONL line(s) in {disp_ho} and append future entries via agent-artifacts handoff",
                    "configHash": _irreversible_digest(f"ho-mal:{malformed_n}:{first_line}"),
                    "evidence": {"malformedLines": malformed_n, "details": details[:10]},
                    "toctou": {"kind": "file", "path": str(ho_path), "fileStat": _file_stat_sig(ho_path)},
                })

            # 1c. Tampered evidence hash or untrusted producer
            bad_ev = [
                ev for ev in (disc.get("evidence") or ())
                if not ev.get("integrityValid") or not ev.get("producerValid")
            ]
            malformed_ev = list(diag.get("malformedEvidence") or ())
            if bad_ev or malformed_ev:
                tampered_n = int(diag.get("tamperedEvidenceCount") or 0)
                untrusted_n = int(diag.get("untrustedProducerCount") or 0)
                sample_items = [
                    {
                        "relPath": str(ev.get("relPath") or ""),
                        "runId": str(ev.get("runId") or ""),
                        "issues": list(ev.get("integrityIssues") or ()),
                    }
                    for ev in bad_ev[:10]
                ]
                for mev in malformed_ev[:5]:
                    if isinstance(mev, dict):
                        sample_items.append({
                            "relPath": str(mev.get("relPath") or ""),
                            "runId": "",
                            "issues": [str(mev.get("error") or "malformed_evidence")],
                        })
                first_bad_path = str(
                    (bad_ev[0].get("path") if bad_ev else None)
                    or (malformed_ev[0].get("path") if malformed_ev else None)
                    or (art_path / "evidence")
                )
                disp_ev = display_path(pathlib.Path(first_bad_path), home_dir)
                total_bad = len(bad_ev) + len(malformed_ev)
                findings.append({
                    "findingKey": f"artifact-evidence-tampered:{ws_id}:{display_path(art_path / 'evidence', home_dir)}",
                    "group": "rules_governance",
                    "category": "workspace_artifact_tampered_evidence",
                    "severity": "high",
                    "riskTier": "manual_decision",
                    "agent": "multi",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"Tampered or unverified evidence in {ws_label} ({total_bad} file(s))",
                    "summary": (
                        f"{disp_ev} failed evidence integrity checks "
                        f"(tampered={tampered_n}, untrustedProducer={untrusted_n}, malformed={len(malformed_ev)})."
                    ),
                    "path": first_bad_path,
                    "displayPath": disp_ev,
                    "suggestedAction": "Re-generate verification proof via scripts/agent-artifacts verify and discard hand-edited evidence JSON",
                    "configHash": _irreversible_digest(
                        "ev-bad:" + "|".join(sorted(f"{x['relPath']}:{','.join(x['issues'])}" for x in sample_items))
                    ),
                    "evidence": {
                        "tamperedCount": tampered_n,
                        "untrustedProducerCount": untrusted_n,
                        "malformedCount": len(malformed_ev),
                        "items": sample_items,
                    },
                    "toctou": {"kind": "file", "path": first_bad_path, "fileStat": _file_stat_sig(pathlib.Path(first_bad_path))},
                })

            # 1d. Invalid or missing manifest.json when `.agent-artifacts/` exists
            if disc.get("present") and disc.get("manifest") is None:
                mpath = art_path / "manifest.json"
                disp_m = display_path(mpath, home_dir)
                findings.append({
                    "findingKey": f"artifact-manifest-invalid:{ws_id}:{disp_m}",
                    "group": "rules_governance",
                    "category": "workspace_artifact_manifest_invalid",
                    "severity": "warn",
                    "riskTier": "manual_decision",
                    "agent": "multi",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"Missing or invalid {ARTIFACT_DIR_NAME}/manifest.json ({ws_label})",
                    "summary": f"{disp_m} is missing or failed schema parsing.",
                    "path": str(mpath),
                    "displayPath": disp_m,
                    "suggestedAction": f"Initialize or repair {disp_m} using scripts/agent-artifacts init",
                    "configHash": _irreversible_digest(f"manifest-bad:{disp_m}"),
                    "evidence": {"errors": list(diag.get("errors") or ())[:6], "warnings": list(diag.get("warnings") or ())[:6]},
                    "toctou": {"kind": "file", "path": str(mpath), "fileStat": _file_stat_sig(mpath)},
                })

        # 2. Root `AGENTS.md` > 24,000 B Antigravity limit
        agents_md = wp / "AGENTS.md"
        if agents_md.is_file():
            try:
                agents_size = int(agents_md.stat().st_size)
            except OSError:
                agents_size = 0
            if agents_size > ANTIGRAVITY_RULE_MAX_BYTES:
                disp_a = display_path(agents_md, home_dir)
                findings.append({
                    "findingKey": f"agents-md-antigravity-budget:{ws_id}:{disp_a}",
                    "group": "rules_governance",
                    "category": "agents_md_byte_budget",
                    "severity": "warn",
                    "riskTier": "manual_decision",
                    "agent": "antigravity",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"AGENTS.md exceeds Antigravity 24,000 B limit ({agents_size:,} B) in {ws_label}",
                    "summary": f"{disp_a} is {agents_size} bytes (> 24,000 B Antigravity per-file cap and will be line-truncated).",
                    "path": str(agents_md),
                    "displayPath": disp_a,
                    "suggestedAction": f"Shrink {disp_a} below 24,000 B (recommended < 8 KiB) and offload procedures into on-demand skills",
                    "configHash": _irreversible_digest(f"ag-cap:{disp_a}:{agents_size // 1024}"),
                    "evidence": {"bytes": agents_size, "limitBytes": ANTIGRAVITY_RULE_MAX_BYTES, "tool": "antigravity"},
                    "toctou": {"kind": "file", "path": str(agents_md), "fileStat": _file_stat_sig(agents_md)},
                })

        # 3. Combined Codex instruction chain > 32,768 B (`project_doc_max_bytes`)
        root_codex_doc = _codex_pick_dir_doc(wp)
        nested_codex_chain = _max_nested_codex_doc_chain(wp)
        if root_codex_doc is not None or nested_codex_chain:
            chain_items: List[Tuple[pathlib.Path, int]] = []
            if global_codex_doc is not None:
                chain_items.append(global_codex_doc)
            if root_codex_doc is not None:
                chain_items.append(root_codex_doc)
            chain_items.extend(nested_codex_chain)
            combined_bytes = sum(sz for _, sz in chain_items)
            if combined_bytes > CODEX_PROJECT_DOC_MAX_BYTES:
                primary_doc = root_codex_doc[0] if root_codex_doc is not None else nested_codex_chain[0][0]
                disp_prim = display_path(primary_doc, home_dir)
                chain_summary = [
                    {"path": display_path(p, home_dir), "bytes": sz}
                    for p, sz in chain_items
                ]
                chain_labels = ", ".join(f"{c['path']} ({c['bytes']} B)" for c in chain_summary)
                findings.append({
                    "findingKey": f"agents-md-codex-budget:{ws_id}:{disp_prim}",
                    "group": "rules_governance",
                    "category": "agents_md_codex_chain_budget",
                    "severity": "warn",
                    "riskTier": "manual_decision",
                    "agent": "codex",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"Combined AGENTS.md chain exceeds Codex 32 KiB limit ({combined_bytes:,} B) in {ws_label}",
                    "summary": f"Combined instruction chain ({chain_labels}) is {combined_bytes} bytes (> 32,768 B Codex project_doc_max_bytes cap).",
                    "path": str(primary_doc),
                    "displayPath": disp_prim,
                    "suggestedAction": "Trim global/root/nested AGENTS.md files so the combined Codex chain stays under 32,768 B",
                    "configHash": _irreversible_digest(f"codex-cap:{disp_prim}:{combined_bytes // 1024}"),
                    "evidence": {
                        "combinedBytes": combined_bytes,
                        "limitBytes": CODEX_PROJECT_DOC_MAX_BYTES,
                        "chain": chain_summary,
                        "tool": "codex",
                    },
                    "toctou": {"kind": "file", "path": str(primary_doc), "fileStat": _file_stat_sig(primary_doc)},
                })

        # 4. `CLAUDE.md` / `.claude/CLAUDE.md` / `CLAUDE.local.md` silently shadowing `AGENTS.md`
        if agents_md.is_file() and not _claude_allows_both_instruction_files(home_dir, wp):
            try:
                agents_real = os.path.realpath(str(agents_md))
            except OSError:
                agents_real = str(agents_md)
            disp_agents = display_path(agents_md, home_dir)
            for rel_claude in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md"):
                cp = wp / rel_claude
                if not cp.is_file():
                    continue
                try:
                    if os.path.realpath(str(cp)) == agents_real:
                        continue
                except OSError:
                    continue
                ctext = _read_bounded_text(cp)
                if ctext is None:
                    continue
                if _CLAUDE_INCLUDE_AGENTS_RE.search(ctext):
                    continue
                disp_c = display_path(cp, home_dir)
                findings.append({
                    "findingKey": f"claude-shadows-agents-md:{ws_id}:{disp_c}",
                    "group": "rules_governance",
                    "category": "claude_shadows_agents_md",
                    "severity": "warn",
                    "riskTier": "manual_decision",
                    "agent": "claude",
                    "workspaceId": ws_id,
                    "workspaceLabel": ws_label,
                    "title": f"{rel_claude} silently shadows AGENTS.md ({ws_label})",
                    "summary": (
                        f"{disp_c} exists alongside {disp_agents} without an `@AGENTS.md` include; "
                        "Claude Code skips AGENTS.md unless `@AGENTS.md` is included or instructionFiles is set to claude-md-and-agents-md."
                    ),
                    "path": str(cp),
                    "displayPath": disp_c,
                    "suggestedAction": f"Add `@AGENTS.md` to {disp_c}, symlink it to AGENTS.md, or set instructionFiles to claude-md-and-agents-md",
                    "configHash": _irreversible_digest(f"claude-shadow:{disp_c}:{disp_agents}"),
                    "evidence": {"shadowingFile": disp_c, "shadowedFile": disp_agents, "relativePath": rel_claude},
                    "toctou": {"kind": "file", "path": str(cp), "fileStat": _file_stat_sig(cp)},
                })

    return findings


def inspect_directory_stats(
    dir_path: pathlib.Path,
    *,
    max_files: int = MAX_DIR_SCAN_FILES,
    exclude_names: Sequence[str] = (),
    exclude_prefixes: Sequence[str] = (),
) -> Dict[str, Any]:
    """Bounded read-only directory walk returning total bytes, file count, latest mtime, suffix distribution, and completeness."""
    total_bytes = 0
    file_count = 0
    symlink_count = 0
    unverified_symlink_count = 0
    latest_mtime = 0.0
    suffix_counts: Counter = Counter()
    truncated = False
    unreadable_count = 0
    excl_set = frozenset(str(x) for x in exclude_names if str(x))
    excl_prefs = tuple(str(x) for x in exclude_prefixes if str(x))
    has_exclusions = bool(excl_set or excl_prefs)
    root_real = os.path.realpath(str(dir_path)).rstrip(os.sep)
    is_node_modules = dir_path.name == "node_modules"

    try:
        st_root = dir_path.stat()
        if not has_exclusions:
            latest_mtime = float(st_root.st_mtime)
    except OSError:
        return {
            "exists": False,
            "bytes": 0,
            "fileCount": 0,
            "symlinkCount": 0,
            "unverifiedSymlinkCount": 0,
            "latestMtime": 0.0,
            "latestMtimeIso": "",
            "suffixDistribution": {},
            "nonCacheSuffixes": [],
            "truncated": False,
            "unreadableCount": 1,
            "incomplete": True,
            "inventoryDigest": "",
        }

    root_str = str(dir_path)
    stack = [root_str]
    inv_entries: List[str] = []
    while stack:
        cur = stack.pop()
        is_root = cur == root_str
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if is_root and (entry.name in excl_set or (excl_prefs and entry.name.startswith(excl_prefs))):
                        continue
                    try:
                        rel_p = os.path.relpath(entry.path, root_str).replace(os.sep, "/")
                        if entry.is_symlink():
                            symlink_count += 1
                            lstat = entry.stat(follow_symlinks=False)
                            if lstat.st_mtime > latest_mtime:
                                latest_mtime = float(lstat.st_mtime)
                            link_target = os.readlink(entry.path)
                            inv_entries.append(f"L:{rel_p}:{link_target}:{int(lstat.st_mtime_ns)}")
                            # Only treat relative node_modules internal links to cache suffixes as rebuildable
                            rebuildable_link = False
                            if is_node_modules and not os.path.isabs(link_target):
                                cand_real = os.path.normpath(os.path.join(os.path.realpath(cur), link_target))
                                if cand_real.startswith(root_real + os.sep):
                                    t_suf = _normalize_suffix(os.path.basename(cand_real))
                                    if t_suf in CACHE_ONLY_SUFFIXES:
                                        rebuildable_link = True
                            if not rebuildable_link:
                                unverified_symlink_count += 1
                            if (file_count + symlink_count) >= max_files:
                                truncated = True
                                break
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            inv_entries.append(f"D:{rel_p}")
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            file_count += 1
                            st = entry.stat(follow_symlinks=False)
                            total_bytes += int(st.st_size)
                            if st.st_mtime > latest_mtime:
                                latest_mtime = float(st.st_mtime)
                            inv_entries.append(f"F:{rel_p}:{int(st.st_size)}:{int(st.st_mtime_ns)}")
                            suf = _normalize_suffix(entry.name)
                            suffix_counts[suf] += 1
                            if (file_count + symlink_count) >= max_files:
                                truncated = True
                                break
                    except OSError:
                        unreadable_count += 1
                        continue
            if truncated:
                break
        except OSError:
            unreadable_count += 1
            continue

    non_cache = sorted(s for s in suffix_counts if s not in CACHE_ONLY_SUFFIXES)
    top_suffixes = dict(sorted(suffix_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12])
    incomplete = bool(truncated or unreadable_count > 0)
    inv_hasher = hashlib.sha256()
    for row_s in sorted(inv_entries):
        inv_hasher.update(row_s.encode("utf-8", errors="replace"))
        inv_hasher.update(b"\n")
    inventory_digest = "sha256:" + inv_hasher.hexdigest()[:24]
    return {
        "exists": True,
        "bytes": total_bytes,
        "fileCount": file_count,
        "symlinkCount": symlink_count,
        "unverifiedSymlinkCount": unverified_symlink_count,
        "latestMtime": latest_mtime,
        "latestMtimeIso": ts_to_iso(latest_mtime) if latest_mtime > 0 else "",
        "suffixDistribution": top_suffixes,
        "nonCacheSuffixes": non_cache,
        "truncated": truncated,
        "unreadableCount": unreadable_count,
        "incomplete": incomplete,
        "inventoryDigest": inventory_digest,
    }


def _parse_worktree_porcelain_z(raw: bytes) -> List[Dict[str, Any]]:
    if not raw:
        return []
    entries: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None and cur.get("worktreePath"):
            entries.append(cur)
        cur = None

    for tok in raw.split(b"\x00"):
        if not tok:
            _flush()
            continue
        text = tok.decode("utf-8", errors="replace")
        if text.startswith("worktree "):
            _flush()
            raw_p = text[len("worktree "):]
            real_p = os.path.realpath(raw_p) if os.path.exists(raw_p) else raw_p
            cur = {
                "worktreePath": real_p,
                "rawPath": raw_p,
                "headSha": "",
                "branch": "",
                "detached": False,
                "bare": False,
                "locked": False,
                "prunable": False,
            }
        elif cur is not None:
            if text.startswith("HEAD "):
                cur["headSha"] = text[5:].strip()
            elif text.startswith("branch "):
                br = text[7:].strip()
                cur["branch"] = br[len("refs/heads/"):] if br.startswith("refs/heads/") else br
            elif text == "detached":
                cur["detached"] = True
            elif text == "bare":
                cur["bare"] = True
            elif text == "locked" or text.startswith("locked "):
                cur["locked"] = True
            elif text == "prunable" or text.startswith("prunable "):
                cur["prunable"] = True
    _flush()
    return entries


def _resolve_main_head_ref(repo_dir: str) -> str:
    """Resolve the repository's integration branch SHA (never arbitrary feature-branch HEAD)."""
    raw_sym, err_sym = _run_git_ro(repo_dir, ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"])
    candidates: List[str] = []
    if not err_sym and raw_sym and raw_sym.strip():
        candidates.append(raw_sym.decode("utf-8", errors="replace").strip())
    candidates.extend([
        "refs/heads/main",
        "refs/heads/master",
        "refs/remotes/origin/main",
        "refs/remotes/origin/master",
    ])
    for cand in candidates:
        raw, err = _run_git_ro(repo_dir, ["rev-parse", "--verify", "--quiet", cand])
        if not err and raw and raw.strip():
            return raw.decode("utf-8", errors="replace").strip()
    return ""


def inspect_worktree_ignored_files(wt_path: str) -> Dict[str, Any]:
    """Inspect git-ignored files inside a worktree to detect non-rebuildable user artifacts (e.g. .env, DBs)."""
    raw, err = _run_git_ro(wt_path, ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"])
    if err or raw is None:
        return {
            "incomplete": True,
            "error": err or "git_ls_files_failed",
            "nonCacheFiles": [],
            "nonCacheCount": 0,
            "nonCacheSuffixes": [],
            "suffixDistribution": {},
        }
    non_cache_files: List[str] = []
    suffix_counts: Counter = Counter()
    for tok in raw.split(b"\x00"):
        if not tok:
            continue
        rel = tok.decode("utf-8", errors="replace").strip()
        if not rel:
            continue
        parts = rel.replace("\\", "/").split("/")
        fname = parts[-1]
        suf = _normalize_suffix(fname)
        suffix_counts[suf] += 1
        in_pure_cache = any(p in PURE_CACHE_DIR_NAMES for p in parts[:-1])
        if not (in_pure_cache and suf in CACHE_ONLY_SUFFIXES):
            non_cache_files.append(rel)
    non_cache_suffixes = sorted({_normalize_suffix(os.path.basename(f)) for f in non_cache_files})
    top_suffixes = dict(sorted(suffix_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12])
    return {
        "incomplete": False,
        "error": "",
        "nonCacheFiles": sorted(non_cache_files)[:30],
        "nonCacheCount": len(non_cache_files),
        "nonCacheSuffixes": non_cache_suffixes,
        "suffixDistribution": top_suffixes,
    }


def _find_all_enclosing_git_roots(path_obj: pathlib.Path, stop_at: Optional[pathlib.Path] = None) -> List[str]:
    """Walk upward from `path_obj` collecting every enclosing Git repository root (nearest first)."""
    try:
        cur = pathlib.Path(os.path.realpath(str(path_obj)))
    except OSError:
        return []
    if cur.is_file():
        cur = cur.parent
    stop_real = os.path.realpath(str(stop_at)) if stop_at is not None else ""
    roots: List[str] = []
    while True:
        try:
            if (cur / ".git").exists():
                roots.append(str(cur))
        except OSError as exc:
            _LOG.debug("Ignored git root probe %s: %s", type(exc).__name__, exc)
            break
        if stop_real and str(cur) == stop_real:
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    return roots


def _find_enclosing_git_root(path_obj: pathlib.Path, stop_at: Optional[pathlib.Path] = None) -> str:
    """Walk upward from `path_obj` to locate the nearest enclosing Git repository root."""
    roots = _find_all_enclosing_git_roots(path_obj, stop_at=stop_at)
    return roots[0] if roots else ""


def _inspect_single_git_root_disposability(git_root: str, dir_path: pathlib.Path) -> Dict[str, Any]:
    try:
        dir_real = os.path.realpath(str(dir_path))
        rel_dir = os.path.relpath(dir_real, git_root).replace("\\", "/")
    except (OSError, ValueError):
        return {
            "inGitRepo": True,
            "repoRoot": git_root,
            "incomplete": True,
            "error": "relpath_failed",
            "trackedCount": 0,
            "dirtyOrUnignoredCount": 0,
            "disposable": False,
        }

    if not rel_dir or rel_dir == "." or rel_dir.startswith(".."):
        return {
            "inGitRepo": False,
            "repoRoot": "",
            "incomplete": False,
            "error": "",
            "trackedCount": 0,
            "dirtyOrUnignoredCount": 0,
            "disposable": False,
        }

    raw_tr, err_tr = _run_git_ro(git_root, ["ls-files", "-z", "--", rel_dir])
    if err_tr or raw_tr is None:
        return {
            "inGitRepo": True,
            "repoRoot": git_root,
            "incomplete": True,
            "error": err_tr or "git_ls_files_failed",
            "trackedCount": 0,
            "dirtyOrUnignoredCount": 0,
            "disposable": False,
        }
    tracked = [t for t in raw_tr.split(b"\x00") if t]

    raw_st, err_st = _run_git_ro(git_root, ["status", "--porcelain", "-uall", "-z", "--", rel_dir])
    if err_st or raw_st is None:
        return {
            "inGitRepo": True,
            "repoRoot": git_root,
            "incomplete": True,
            "error": err_st or "git_status_failed",
            "trackedCount": len(tracked),
            "dirtyOrUnignoredCount": 0,
            "disposable": False,
        }
    status_entries = [t for t in raw_st.split(b"\x00") if t]
    disposable = (len(tracked) == 0) and (len(status_entries) == 0)
    return {
        "inGitRepo": True,
        "repoRoot": git_root,
        "incomplete": False,
        "error": "",
        "trackedCount": len(tracked),
        "dirtyOrUnignoredCount": len(status_entries),
        "disposable": disposable,
    }


def inspect_cache_dir_git_disposability(
    dir_path: pathlib.Path,
    *,
    repo_root: str = "",
    outer_repo_root: str = "",
) -> Dict[str, Any]:
    """Verify whether a candidate cache directory is disposable (untracked, unedited, git-ignored).

    Resolves EVERY enclosing Git repository (nearest nested repo outward to outer workspace)
    so neither nested repositories nor outer repositories tracking nested paths can be bypassed.
    """
    ordered_roots: List[str] = []
    for cand in _find_all_enclosing_git_roots(dir_path):
        if cand and cand not in ordered_roots:
            ordered_roots.append(cand)
    for extra in (repo_root, outer_repo_root):
        if not extra:
            continue
        try:
            if (pathlib.Path(extra) / ".git").exists():
                real_ex = os.path.realpath(extra)
                if real_ex and real_ex not in ordered_roots:
                    ordered_roots.append(real_ex)
        except OSError as exc:
            _LOG.debug("Ignored repo_root git check %s: %s", type(exc).__name__, exc)

    if not ordered_roots:
        has_cachedir_tag = False
        try:
            has_cachedir_tag = (dir_path / "CACHEDIR.TAG").is_file()
        except OSError:
            has_cachedir_tag = False
        disposable = has_cachedir_tag or (dir_path.name in _UNAMBIGUOUS_NON_GIT_CACHE_NAMES)
        return {
            "inGitRepo": False,
            "repoRoot": "",
            "outerRepoRoot": "",
            "incomplete": False,
            "error": "",
            "trackedCount": 0,
            "dirtyOrUnignoredCount": 0,
            "disposable": disposable,
        }

    nearest_root = ordered_roots[0]
    outer_root = ordered_roots[-1] if len(ordered_roots) > 1 else ""
    primary = _inspect_single_git_root_disposability(nearest_root, dir_path)
    primary["outerRepoRoot"] = outer_root
    if primary.get("incomplete") or not primary.get("disposable"):
        return primary

    for enc_root in ordered_roots[1:]:
        enc = _inspect_single_git_root_disposability(enc_root, dir_path)
        if enc.get("inGitRepo") and (enc.get("incomplete") or not enc.get("disposable")):
            enc["outerRepoRoot"] = outer_root or enc_root
            return enc
    return primary


def scan_workspace_rot(
    home_dir: pathlib.Path,
    code_root: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    *,
    now_ts: float,
    dir_size_threshold_bytes: int = DEFAULT_DIR_SIZE_THRESHOLD_BYTES,
    stash_age_days: float = DEFAULT_STASH_AGE_DAYS,
    scan_failures: Optional[List[Dict[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """Scan active workspaces for dirty git state, stale stashes, zombie worktrees, and large temp/cache dirs."""
    findings: List[Dict[str, Any]] = []
    seen_dirs: Set[str] = set()
    seen_worktrees: Set[str] = set()
    stash_cutoff = now_ts - (stash_age_days * 86400.0)

    def _rec_failure(scope: str, key_prefix: str, err: str, repo_root: str = "") -> None:
        if scan_failures is not None:
            scan_failures.append({
                "scope": scope,
                "keyPrefix": key_prefix,
                "repoRoot": repo_root,
                "error": str(err or "scan_error"),
            })

    for ws in sorted(workspaces, key=lambda w: str(w.get("fullPath") or "")):
        wp = pathlib.Path(ws["fullPath"])
        ws_id = str(ws.get("id") or "")
        ws_label = str(ws.get("label") or wp.name)
        if not wp.is_dir():
            continue
        wp_str = str(wp)
        disp_ws = display_path(wp, home_dir)

        # Git checks if repo
        if (wp / ".git").exists():
            # 1. Dirty working tree (always override status.showUntrackedFiles with -uall)
            raw_st, err_st = _run_git_ro(wp_str, ["status", "--porcelain", "-uall", "-z"])
            if err_st:
                _rec_failure("git_dirty", f"git-dirty:{ws_id}:{disp_ws}", err_st, wp_str)
            elif raw_st:
                entries = [x for x in raw_st.split(b"\x00") if x]
                if entries:
                    dirty_digest = _irreversible_digest(raw_st.decode("utf-8", errors="replace"))
                    findings.append({
                        "findingKey": f"git-dirty:{ws_id}:{disp_ws}",
                        "group": "workspace_rot",
                        "category": "git_dirty",
                        "severity": "warn",
                        "riskTier": "manual_decision",
                        "agent": "git",
                        "workspaceId": ws_id,
                        "workspaceLabel": ws_label,
                        "title": f"Uncommitted changes in {ws_label} ({len(entries)} file(s))",
                        "summary": f"{disp_ws} has {len(entries)} uncommitted or untracked path(s).",
                        "path": wp_str,
                        "displayPath": disp_ws,
                        "suggestedAction": f"Review, commit, or discard uncommitted changes in {disp_ws}",
                        "configHash": _irreversible_digest(f"dirty:{len(entries)}"),
                        "evidence": {"dirtyCount": len(entries)},
                        "toctou": {"kind": "git_repo", "check": "dirty", "path": wp_str, "dirtyCount": len(entries), "dirtyDigest": dirty_digest},
                    })

            # 2. Unpushed commits
            raw_up, err_up = _run_git_ro(
                wp_str,
                ["for-each-ref", "--format=%(refname:short)\t%(upstream:short)\t%(upstream:track)", "refs/heads"],
            )
            if err_up:
                _rec_failure("git_unpushed", f"git-unpushed:{ws_id}:{disp_ws}", err_up, wp_str)
            elif raw_up:
                ahead_branches: List[str] = []
                for ln in raw_up.decode("utf-8", errors="replace").splitlines():
                    parts = ln.split("\t")
                    if len(parts) >= 3 and "ahead " in parts[2]:
                        ahead_branches.append(f"{parts[0]} {parts[2]}")
                if ahead_branches:
                    sorted_ahead = sorted(ahead_branches)
                    findings.append({
                        "findingKey": f"git-unpushed:{ws_id}:{disp_ws}",
                        "group": "workspace_rot",
                        "category": "git_unpushed",
                        "severity": "warn",
                        "riskTier": "manual_decision",
                        "agent": "git",
                        "workspaceId": ws_id,
                        "workspaceLabel": ws_label,
                        "title": f"Unpushed commits in {ws_label}",
                        "summary": f"Branch(es) ahead of upstream in {disp_ws}: {', '.join(sorted_ahead[:4])}.",
                        "path": wp_str,
                        "displayPath": disp_ws,
                        "suggestedAction": f"Push or archive local commits in {disp_ws}",
                        "configHash": _irreversible_digest("unpushed:" + "|".join(sorted_ahead)),
                        "evidence": {"branches": sorted_ahead[:10]},
                        "toctou": {"kind": "git_repo", "check": "unpushed", "path": wp_str, "branches": sorted_ahead},
                    })

            # 3. Stale stashes (>7d)
            raw_stash, err_stash = _run_git_ro(wp_str, ["stash", "list", "--format=%gd\t%ct\t%gs"])
            if err_stash:
                _rec_failure("stale_stash", f"git-stale-stash:{ws_id}:{disp_ws}", err_stash, wp_str)
            elif raw_stash:
                stale_stashes: List[Dict[str, Any]] = []
                for ln in raw_stash.decode("utf-8", errors="replace").splitlines():
                    parts = ln.split("\t", 2)
                    if len(parts) >= 2 and parts[1].isdigit():
                        ts = float(parts[1])
                        if ts < stash_cutoff:
                            stale_stashes.append({
                                "ref": parts[0],
                                "ageDays": round((now_ts - ts) / 86400.0, 1),
                                "summary": (parts[2] if len(parts) > 2 else "")[:100],
                            })
                if stale_stashes:
                    findings.append({
                        "findingKey": f"git-stale-stash:{ws_id}:{disp_ws}",
                        "group": "workspace_rot",
                        "category": "stale_stash",
                        "severity": "warn",
                        "riskTier": "manual_decision",
                        "agent": "git",
                        "workspaceId": ws_id,
                        "workspaceLabel": ws_label,
                        "title": f"{len(stale_stashes)} stale stash(es) in {ws_label} (>7d)",
                        "summary": f"{disp_ws} has {len(stale_stashes)} stash(es) older than {int(stash_age_days)} days (oldest {max(s['ageDays'] for s in stale_stashes)}d).",
                        "path": wp_str,
                        "displayPath": disp_ws,
                        "suggestedAction": f"Inspect and apply or drop stale stashes in {disp_ws}",
                        "configHash": _irreversible_digest(f"stash:{len(stale_stashes)}:{stale_stashes[0]['ref']}"),
                        "evidence": {"stashes": stale_stashes[:8]},
                        "toctou": {
                            "kind": "git_repo",
                            "check": "stale_stash",
                            "path": wp_str,
                            "stashRefs": [s["ref"] for s in stale_stashes],
                            "stashAgeDays": stash_age_days,
                        },
                    })

            # 4. Linked Git worktrees (secondary worktrees beyond main checkout)
            raw_wt, err_wt = _run_git_ro(wp_str, ["worktree", "list", "--porcelain", "-z"])
            if err_wt:
                _rec_failure("worktree_list", "worktree:", err_wt, wp_str)
            elif raw_wt:
                wts = _parse_worktree_porcelain_z(raw_wt)
                main_real = os.path.realpath(wp_str)
                main_head = _resolve_main_head_ref(wp_str)
                for wt in wts[1:]:
                    wt_p = wt["worktreePath"]
                    if not wt_p or wt_p == main_real or wt_p in seen_worktrees:
                        continue
                    seen_worktrees.add(wt_p)
                    wt_path_obj = pathlib.Path(wt_p)
                    wt_exists = wt_path_obj.is_dir()
                    is_missing = bool(wt["prunable"] or not wt_exists)
                    is_clean = False
                    is_merged = False
                    ignored_info: Dict[str, Any] = {
                        "incomplete": False,
                        "error": "",
                        "nonCacheFiles": [],
                        "nonCacheCount": 0,
                        "nonCacheSuffixes": [],
                        "suffixDistribution": {},
                    }
                    # Verify commit ancestry against the integration branch independently of worktree existence
                    if main_head and wt["headSha"]:
                        rc_m, _, _, err_m = run_cmd_headless(
                            ["git", "-c", "core.fsmonitor=false", "--no-optional-locks", "-C", wp_str, "merge-base", "--is-ancestor", wt["headSha"], main_head],
                            env=_clean_git_env(),
                            timeout=3.0,
                        )
                        is_merged = (not err_m) and (rc_m == 0)

                    if not is_missing:
                        wt_st, wt_err = _run_git_ro(wt_p, ["status", "--porcelain", "-uall", "-z"])
                        is_clean = (not wt_err) and (wt_st == b"")
                        ignored_info = inspect_worktree_ignored_files(wt_p)

                    dir_stats = inspect_directory_stats(wt_path_obj) if wt_exists else {
                        "exists": False,
                        "bytes": 0,
                        "fileCount": 0,
                        "latestMtime": 0.0,
                        "latestMtimeIso": "",
                        "suffixDistribution": {},
                        "nonCacheSuffixes": [],
                        "truncated": False,
                        "unreadableCount": 0,
                        "incomplete": False,
                        "inventoryDigest": "",
                    }
                    wt_non_cache_sufs = list(ignored_info.get("nonCacheSuffixes") or ())
                    wt_ignored_incomplete = bool(ignored_info.get("incomplete"))
                    wt_safe_low_risk = (
                        not is_missing
                        and is_merged
                        and is_clean
                        and not wt["locked"]
                        and not wt_non_cache_sufs
                        and not wt_ignored_incomplete
                        and not dir_stats.get("incomplete")
                    )
                    disp_wt = display_path(wt_path_obj, home_dir.resolve())
                    if is_missing:
                        status_label = "missing/prunable (merged HEAD)" if is_merged else "missing/prunable (unmerged HEAD)"
                    elif wt_safe_low_risk:
                        status_label = "merged & clean"
                    elif is_merged and is_clean and wt_non_cache_sufs:
                        status_label = "contains ignored non-cache files"
                    elif not is_clean:
                        status_label = "dirty"
                    else:
                        status_label = "unmerged"

                    findings.append({
                        "findingKey": f"worktree:{disp_wt}",
                        "group": "workspace_rot",
                        "category": "zombie_worktree",
                        "severity": "info" if wt_safe_low_risk else "warn",
                        "riskTier": "low_risk" if wt_safe_low_risk else "manual_decision",
                        "actionKind": "worktree_prune_review" if is_missing else "worktree_remove",
                        "agent": "git",
                        "workspaceId": ws_id,
                        "workspaceLabel": ws_label,
                        "title": f"Linked worktree ({ws_label}): {wt_path_obj.name}",
                        "summary": f"{disp_wt} ({wt['branch'] or 'detached'}) — {status_label}.",
                        "path": wt_p,
                        "displayPath": disp_wt,
                        "repoRoot": wp_str,
                        "sizeBytes": int(dir_stats["bytes"]),
                        "suggestedAction": (
                            f"Inspect commit ancestry ({wt['headSha'][:8] or 'unknown'}) and prune stale worktree metadata in {disp_ws} after review"
                            if is_missing
                            else (
                                "Export a TOCTOU-verified Decision Handoff to remove this merged, clean worktree after review"
                                if wt_safe_low_risk
                                else f"Inspect uncommitted, unmerged, or ignored files in {disp_wt} before removing"
                            )
                        ),
                        "configHash": _irreversible_digest(
                            f"wt:{wt['headSha']}:{is_missing}:{is_clean}:{is_merged}:{wt['locked']}:{'|'.join(wt_non_cache_sufs)}:{wt_ignored_incomplete}"
                        ),
                        "worktreeMeta": {
                            "branch": wt["branch"],
                            "headSha": wt["headSha"],
                            "exists": wt_exists,
                            "isClean": is_clean,
                            "isMerged": is_merged,
                            "locked": wt["locked"],
                            "prunable": wt["prunable"],
                            "repoRoot": wp_str,
                            "ignoredNonCacheCount": int(ignored_info.get("nonCacheCount") or 0),
                            "ignoredNonCacheSuffixes": wt_non_cache_sufs,
                            "ignoredNonCacheSamples": list(ignored_info.get("nonCacheFiles") or ())[:8],
                            "ignoredScanIncomplete": wt_ignored_incomplete,
                        },
                        "dirStats": {
                            **dir_stats,
                            "nonCacheSuffixes": wt_non_cache_sufs,
                            "suffixDistribution": dict(ignored_info.get("suffixDistribution") or {}),
                        },
                        "toctou": (
                            {"kind": "none"}
                            if is_missing
                            else {
                                "kind": "worktree",
                                "path": wt_p,
                                "repoRoot": wp_str,
                                "headSha": wt["headSha"],
                                "isClean": is_clean,
                                "isMerged": is_merged,
                                "latestMtime": dir_stats["latestMtime"],
                                "fileCount": dir_stats["fileCount"],
                                "nonCacheSuffixes": wt_non_cache_sufs,
                                "inventoryDigest": dir_stats.get("inventoryDigest") or "",
                            }
                        ),
                    })

        # 5. Large temp / build / cache directories inside workspace (bounded depth <= 3)
        def _walk_candidate_dirs(base: pathlib.Path, depth: int) -> None:
            if depth > 3:
                return
            try:
                children = sorted(base.iterdir(), key=lambda x: x.name)
            except OSError as exc:
                _rec_failure("workspace_dir_walk", f"large-dir:{display_path(base, home_dir)}/", f"os_error:{type(exc).__name__}", wp_str)
                return
            for ch in children:
                try:
                    if ch.is_symlink() or not ch.is_dir():
                        continue
                except OSError:
                    continue
                if ch.name == ".git":
                    continue
                if ch.name in CANDIDATE_SCAN_DIR_NAMES:
                    rp = os.path.realpath(str(ch))
                    if rp in seen_dirs:
                        continue
                    seen_dirs.add(rp)
                    stats = inspect_directory_stats(ch)
                    disp_d = display_path(ch, home_dir)
                    if stats["bytes"] < dir_size_threshold_bytes:
                        if stats.get("incomplete"):
                            _rec_failure("large_dir_incomplete", f"large-dir:{disp_d}", "dir_scan_incomplete", wp_str)
                        continue
                    if stats["bytes"] >= dir_size_threshold_bytes:
                        is_pure_cache = ch.name in PURE_CACHE_DIR_NAMES
                        git_own = inspect_cache_dir_git_disposability(ch, repo_root=wp_str if (wp / ".git").exists() else "")
                        cache_low_risk = bool(
                            is_pure_cache
                            and not stats["nonCacheSuffixes"]
                            and not stats["incomplete"]
                            and not stats["unverifiedSymlinkCount"]
                            and git_own.get("disposable")
                            and not git_own.get("incomplete")
                        )
                        findings.append({
                            "findingKey": f"large-dir:{disp_d}",
                            "group": "workspace_rot",
                            "category": "large_temp_or_cache_dir",
                            "severity": "info" if cache_low_risk else "warn",
                            "riskTier": "low_risk" if cache_low_risk else "manual_decision",
                            "actionKind": "cache_clean",
                            "agent": "workspace",
                            "workspaceId": ws_id,
                            "workspaceLabel": ws_label,
                            "title": f"Large {'cache' if is_pure_cache else 'temp/artifact'} dir: {ch.name} ({ws_label})",
                            "summary": f"{disp_d} uses {round(stats['bytes'] / (1024 * 1024), 1)} MiB across {stats['fileCount']} file(s).",
                            "path": str(ch),
                            "displayPath": disp_d,
                            "repoRoot": str(git_own.get("repoRoot") or (wp_str if (wp / ".git").exists() else "")),
                            "outerRepoRoot": str(git_own.get("outerRepoRoot") or (wp_str if (wp / ".git").exists() and os.path.realpath(wp_str) != os.path.realpath(str(git_own.get("repoRoot") or wp_str)) else "")),
                            "sizeBytes": int(stats["bytes"]),
                            "isPureCacheDir": is_pure_cache,
                            "gitOwnership": git_own,
                            "suggestedAction": (
                                f"Export a TOCTOU-verified Decision Handoff to clean rebuildable cache {disp_d}"
                                if cache_low_risk
                                else f"Inspect git ownership, non-cache contents, or mtime of {disp_d} before removing"
                            ),
                            "configHash": _irreversible_digest(
                                f"dir:{disp_d}:{is_pure_cache}:{git_own.get('disposable')}:{git_own.get('trackedCount')}:{git_own.get('dirtyOrUnignoredCount')}"
                            ),
                            "dirStats": stats,
                            "toctou": {
                                "kind": "directory",
                                "path": str(ch),
                                "repoRoot": str(git_own.get("repoRoot") or (wp_str if (wp / ".git").exists() else "")),
                                "outerRepoRoot": str(git_own.get("outerRepoRoot") or (wp_str if (wp / ".git").exists() and os.path.realpath(wp_str) != os.path.realpath(str(git_own.get("repoRoot") or wp_str)) else "")),
                                "latestMtime": stats["latestMtime"],
                                "fileCount": stats["fileCount"],
                                "nonCacheSuffixes": list(stats["nonCacheSuffixes"]),
                                "inventoryDigest": stats.get("inventoryDigest") or "",
                            },
                        })
                    continue
                if not ch.name.startswith(".") and depth < 3:
                    _walk_candidate_dirs(ch, depth + 1)

        _walk_candidate_dirs(wp, 1)

    # Also scan top-level temp/artifact dirs directly under code_root (.tmp, .recovery, .delivery, outputs)
    try:
        if code_root.is_dir():
            for ch in sorted(code_root.iterdir(), key=lambda x: x.name):
                if ch.name not in TEMP_ARTIFACT_DIR_NAMES:
                    continue
                try:
                    if ch.is_symlink() or not ch.is_dir():
                        continue
                except OSError:
                    continue
                rp = os.path.realpath(str(ch))
                if rp in seen_dirs:
                    continue
                seen_dirs.add(rp)
                stats = inspect_directory_stats(ch)
                disp_d = display_path(ch, home_dir)
                if stats["bytes"] < dir_size_threshold_bytes:
                    if stats.get("incomplete"):
                        _rec_failure("large_dir_incomplete", f"large-dir:{disp_d}", "dir_scan_incomplete", "")
                    continue
                if stats["bytes"] >= dir_size_threshold_bytes:
                    findings.append({
                        "findingKey": f"large-dir:{disp_d}",
                        "group": "workspace_rot",
                        "category": "large_temp_or_cache_dir",
                        "severity": "warn",
                        "riskTier": "manual_decision",
                        "actionKind": "cache_clean",
                        "agent": "workspace",
                        "workspaceId": "",
                        "workspaceLabel": code_root.name,
                        "title": f"Large code-root artifact dir: {ch.name}",
                        "summary": f"{disp_d} uses {round(stats['bytes'] / (1024 * 1024), 1)} MiB across {stats['fileCount']} file(s).",
                        "path": str(ch),
                        "displayPath": disp_d,
                        "sizeBytes": int(stats["bytes"]),
                        "isPureCacheDir": False,
                        "suggestedAction": f"Inspect suffix distribution and latest mtime of {disp_d} before deciding",
                        "configHash": _irreversible_digest(f"dir:{disp_d}:False"),
                        "dirStats": stats,
                        "toctou": {
                            "kind": "directory",
                            "path": str(ch),
                            "latestMtime": stats["latestMtime"],
                            "fileCount": stats["fileCount"],
                            "nonCacheSuffixes": list(stats["nonCacheSuffixes"]),
                            "inventoryDigest": stats.get("inventoryDigest") or "",
                        },
                    })
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    return findings


def _parse_ps_etime_seconds(etime: str) -> float:
    """Parse POSIX `ps -o etime` (`[[dd-]hh:]mm:ss`) into seconds."""
    s = etime.strip()
    if not s:
        return 0.0
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        if d_part.isdigit():
            days = int(d_part)
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0.0
    if len(nums) == 3:
        return float(days * 86400 + nums[0] * 3600 + nums[1] * 60 + nums[2])
    if len(nums) == 2:
        return float(days * 86400 + nums[0] * 60 + nums[1])
    if len(nums) == 1:
        return float(days * 86400 + nums[0])
    return 0.0


def _default_ps_probe(scan_failures: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, Any]]:
    rc, out, _, err = run_cmd_headless(["ps", "-axo", "pid=,ppid=,etime=,pcpu=,rss=,command="], timeout=3.0)
    if err or rc != 0 or not out:
        if scan_failures is not None:
            scan_failures.append({
                "scope": "orphan_processes",
                "keyPrefix": "orphan-proc:",
                "repoRoot": "",
                "error": err or f"ps_rc_{rc}",
            })
        return []
    rows: List[Dict[str, Any]] = []
    for raw in out.decode("utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pcpu = float(parts[3])
            rss_kb = int(parts[4])
        except ValueError:
            continue
        rows.append({
            "pid": pid,
            "ppid": ppid,
            "etime": parts[2],
            "elapsedSec": _parse_ps_etime_seconds(parts[2]),
            "cpuPct": pcpu,
            "rssKb": rss_kb,
            "command": parts[5],
        })
    return rows


def _match_path_to_workspace(
    candidate_path: str,
    ws_entries: Sequence[Tuple[str, WorkspaceNode]],
) -> Optional[WorkspaceNode]:
    if not candidate_path or not candidate_path.startswith("/"):
        return None
    try:
        cand_real = os.path.realpath(candidate_path).rstrip(os.sep)
    except OSError:
        cand_real = candidate_path.rstrip(os.sep)
    best: Optional[WorkspaceNode] = None
    best_len = -1
    for ws_real, ws in ws_entries:
        if cand_real == ws_real or cand_real.startswith(ws_real + os.sep):
            if len(ws_real) > best_len:
                best = ws
                best_len = len(ws_real)
    return best


def _extract_abs_paths_from_cmd(raw_cmd: str) -> List[str]:
    try:
        tokens = shlex.split(raw_cmd)
    except ValueError:
        tokens = raw_cmd.split()
    out: List[str] = []
    for tok in tokens:
        t = tok.strip()
        if t.startswith("/"):
            out.append(t)
        elif "=" in t:
            rhs = t.split("=", 1)[1].strip()
            if rhs.startswith("/"):
                out.append(rhs)
    return out


def scan_orphan_processes(
    *,
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode] = (),
    min_orphan_age_sec: float = 6 * 3600.0,
    process_probe: Optional[Callable[[], Sequence[Mapping[str, Any]]]] = None,
    boot_id_override: Optional[str] = None,
    proc_start_us_fn: Optional[Callable[[int], Optional[int]]] = None,
    proc_exe_path_fn: Optional[Callable[[int], Optional[str]]] = None,
    proc_cwd_fn: Optional[Callable[[int], Optional[str]]] = None,
    scan_failures: Optional[List[Dict[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """Detect orphaned dev / MCP / test-stub processes and attach TOCTOU process & workspace identity."""
    rows = list(process_probe() if process_probe is not None else _default_ps_probe(scan_failures))
    if not rows:
        return []
    boot_id = boot_id_override or get_boot_id()
    start_fn = proc_start_us_fn or get_proc_start_us
    exe_fn = proc_exe_path_fn or get_proc_exe_path
    cwd_fn = proc_cwd_fn or get_proc_cwd
    my_pid = os.getpid()
    my_ppid = os.getppid()
    home_real = os.path.realpath(str(home_dir)).rstrip(os.sep)
    ws_entries: List[Tuple[str, WorkspaceNode]] = []
    for ws in workspaces:
        fp = str(ws.get("fullPath") or "").strip()
        if fp:
            ws_entries.append((os.path.realpath(fp).rstrip(os.sep), ws))
    findings: List[Dict[str, Any]] = []

    for row in sorted(rows, key=lambda r: int(r.get("pid") or 0)):
        pid = int(row.get("pid") or 0)
        ppid = int(row.get("ppid") or 0)
        if pid <= 1 or pid in (my_pid, my_ppid):
            continue
        raw_cmd = str(row.get("command") or "").strip()
        if not raw_cmd or _EXCLUDED_PROCESS_PATTERNS.search(raw_cmd):
            continue
        elapsed_sec = float(row.get("elapsedSec") if row.get("elapsedSec") is not None else _parse_ps_etime_seconds(str(row.get("etime") or "")))
        # Authoritative OS executable path (never split `ps command=` on whitespace, which breaks paths with spaces!)
        auth_exe = str(row.get("exePath") or "").strip() or (exe_fn(pid) or "")
        deleted_bin = False
        if auth_exe:
            if auth_exe.endswith(" (deleted)"):
                deleted_bin = True
            elif auth_exe.startswith("/") and not auth_exe.startswith(("/System/", "/usr/libexec/", "/usr/sbin/")):
                try:
                    if not os.path.exists(auth_exe):
                        deleted_bin = True
                except OSError:
                    deleted_bin = False
        is_dev_orphan = ppid == 1 and elapsed_sec >= min_orphan_age_sec and bool(_ORPHAN_DEV_PATTERNS.search(raw_cmd))
        if not (deleted_bin and ppid == 1) and not is_dev_orphan:
            continue

        # Capture authoritative process working directory & workspace/repo association
        raw_cwd = str(row.get("cwd") or "").strip() or (cwd_fn(pid) or "")
        clean_cwd = raw_cwd[:-10].strip() if raw_cwd.endswith(" (deleted)") else raw_cwd
        cwd_ok = bool(clean_cwd and clean_cwd.startswith("/"))
        cwd_real = os.path.realpath(clean_cwd).rstrip(os.sep) if cwd_ok else ""
        cwd_is_generic = bool(cwd_ok and (cwd_real in ("", home_real) or clean_cwd == "/"))

        matched_ws = _match_path_to_workspace(clean_cwd, ws_entries) if cwd_ok else None
        if matched_ws is None and auth_exe:
            clean_exe = auth_exe[:-10].strip() if auth_exe.endswith(" (deleted)") else auth_exe
            matched_ws = _match_path_to_workspace(clean_exe, ws_entries)
        if matched_ws is None:
            for tok_p in _extract_abs_paths_from_cmd(raw_cmd):
                cand_ws = _match_path_to_workspace(tok_p, ws_entries)
                if cand_ws is not None:
                    matched_ws = cand_ws
                    break

        matched_ws_id = str(matched_ws.get("id") or "") if matched_ws is not None else ""
        matched_ws_label = str(matched_ws.get("label") or "") if matched_ws is not None else ""
        matched_repo_root = str(matched_ws.get("fullPath") or "") if matched_ws is not None else ""
        if not matched_repo_root and cwd_ok and not cwd_is_generic:
            matched_repo_root = _find_enclosing_git_root(pathlib.Path(clean_cwd), stop_at=home_dir) or clean_cwd

        association_verified = bool(cwd_ok and (not cwd_is_generic or bool(matched_repo_root)))

        scrubbed_cmd = scrub_sensitive_text(raw_cmd)
        cmd_hash = _irreversible_digest(scrubbed_cmd)
        start_us = start_fn(pid)
        rss_mb = round(int(row.get("rssKb") or 0) / 1024.0, 1)
        exe_display_src = auth_exe or raw_cmd.split(None, 1)[0]
        proc_name = os.path.basename(exe_display_src.replace(" (deleted)", "")) or "proc"
        reason = "executable deleted on disk" if deleted_bin else f"orphaned PPID=1 dev/MCP process running {round(elapsed_sec / 3600.0, 1)}h"
        disp_cwd = display_path(pathlib.Path(clean_cwd), home_dir) if cwd_ok else ""
        findings.append({
            "findingKey": f"orphan-proc:{pid}:{cmd_hash}",
            "group": "orphan_processes",
            "category": "orphan_process",
            "severity": "warn",
            "riskTier": "manual_decision",
            "actionKind": "process_kill",
            "agent": "process",
            "workspaceId": matched_ws_id,
            "workspaceLabel": matched_ws_label,
            "repoRoot": matched_repo_root,
            "cwd": clean_cwd,
            "processAssociationVerified": association_verified,
            "title": f"Orphan process PID {pid} ({proc_name})",
            "summary": f"{reason}; RSS {rss_mb} MiB — `{scrubbed_cmd[:110]}`",
            "path": auth_exe if auth_exe.startswith("/") else clean_cwd,
            "displayPath": disp_cwd or (display_path(pathlib.Path(auth_exe), home_dir) if auth_exe.startswith("/") else proc_name),
            "suggestedAction": f"Review PID {pid} ({proc_name}) ownership and export a TOCTOU-verified Decision Handoff before terminating.",
            "configHash": _irreversible_digest(f"{cmd_hash}:{cwd_real}:{association_verified}"),
            "evidence": {
                "pid": pid,
                "ppid": ppid,
                "elapsedHours": round(elapsed_sec / 3600.0, 1),
                "rssMb": rss_mb,
                "deletedBinary": deleted_bin,
                "cwd": disp_cwd,
                "workspaceAssociationVerified": association_verified,
                "commandSummary": scrubbed_cmd[:160],
            },
            "toctou": {
                "kind": "process",
                "bootId": boot_id,
                "pid": pid,
                "startUs": int(start_us) if start_us is not None else 0,
                "cmdHash": cmd_hash,
                "cwd": raw_cwd,
                "associationVerified": association_verified,
            },
        })

    return findings


def scan_self_storage(
    home_dir: pathlib.Path,
    agent_lens_home: pathlib.Path,
    backup_root: pathlib.Path,
    *,
    xdg_data_dir: Optional[pathlib.Path] = None,
    size_threshold_bytes: int = DEFAULT_SELF_STORAGE_THRESHOLD_BYTES,
    backup_count_threshold: int = DEFAULT_BACKUP_COUNT_THRESHOLD,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Inspect Backread's own runtime state, archives, blind replays, and backup directory."""
    data_dir = xdg_data_dir or (home_dir / ".local" / "share" / "agent-lens")
    targets = [
        ("runtime_home", "Runtime state (~/.agent-lens)", agent_lens_home, tuple(sorted(CHECKUP_OWNED_FILES)), CHECKUP_OWNED_PREFIXES),
        ("data_store", "Ledger & archives (~/.local/share/agent-lens)", data_dir, (), ()),
        ("backups", "Config backups", backup_root, (), ()),
    ]
    summary_rows: List[Dict[str, Any]] = []
    findings: List[Dict[str, Any]] = []
    total_bytes = 0

    for key, label, path_obj, excl_names, excl_prefs in targets:
        stats = (
            inspect_directory_stats(path_obj, exclude_names=excl_names, exclude_prefixes=excl_prefs)
            if path_obj.is_dir()
            else {
                "exists": False,
                "bytes": 0,
                "fileCount": 0,
                "latestMtime": 0.0,
                "latestMtimeIso": "",
                "suffixDistribution": {},
                "nonCacheSuffixes": [],
                "truncated": False,
                "unreadableCount": 0,
                "incomplete": False,
            }
        )
        total_bytes += int(stats["bytes"])
        entry_count = 0
        excl_set = frozenset(excl_names)
        try:
            if path_obj.is_dir():
                entry_count = sum(
                    1
                    for ch in path_obj.iterdir()
                    if ch.name not in excl_set and not (excl_prefs and ch.name.startswith(excl_prefs))
                )
        except OSError:
            entry_count = 0
        disp = display_path(path_obj, home_dir)
        summary_rows.append({
            "key": key,
            "label": label,
            "path": str(path_obj),
            "displayPath": disp,
            "exists": bool(stats["exists"]),
            "bytes": int(stats["bytes"]),
            "fileCount": int(stats["fileCount"]),
            "entryCount": entry_count,
            "latestMtimeIso": stats["latestMtimeIso"],
        })

        over_size = stats["exists"] and stats["bytes"] >= size_threshold_bytes
        over_backup_cnt = key == "backups" and stats["exists"] and entry_count >= backup_count_threshold
        if over_size or over_backup_cnt:
            findings.append({
                "findingKey": f"self-storage:{key}:{disp}",
                "group": "self_storage",
                "category": "self_storage_bloat",
                "severity": "warn",
                "riskTier": "manual_decision",
                "actionKind": "self_storage_review",
                "agent": "backread",
                "workspaceId": "",
                "title": f"Backread {label} growth ({round(stats['bytes'] / (1024 * 1024), 1)} MiB)",
                "summary": f"{disp} holds {entry_count} top-level item(s), {stats['fileCount']} file(s), {round(stats['bytes'] / (1024 * 1024), 1)} MiB.",
                "path": str(path_obj),
                "displayPath": disp,
                "sizeBytes": int(stats["bytes"]),
                "isPureCacheDir": False,
                "suggestedAction": f"Prune old backups or frozen replays under {disp} manually",
                "configHash": _irreversible_digest(f"self:{key}:{entry_count // 10}"),
                "dirStats": stats,
                "toctou": {
                    "kind": "directory",
                    "path": str(path_obj),
                    "latestMtime": stats["latestMtime"],
                    "fileCount": stats["fileCount"],
                    "nonCacheSuffixes": list(stats["nonCacheSuffixes"]),
                    "inventoryDigest": stats.get("inventoryDigest") or "",
                    "excludeNames": list(excl_names),
                    "excludePrefixes": list(excl_prefs),
                },
            })

    return {"totalBytes": total_bytes, "locations": summary_rows}, findings
