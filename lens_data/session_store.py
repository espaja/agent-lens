"""Read local sessions and derive diagnostics."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import sqlite3
import stat
import sys
import threading
import time
from collections import Counter, deque
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .antigravity_status import group_status, recorded_status, report_rank, running_flag
from .compactions import Compactions
from .parse_cache import (
    cache_get as parse_cache_get,
    cache_put as parse_cache_put,
    file_stat_sig as parse_file_stat_sig,
    is_path_under_home,
)
from .schema import (
    SCHEMA_VERSION,
    ArtifactRef,
    AwakenedItem,
    BoardPost,
    CardiogramData,
    CardiogramLane,
    CardiogramSlice,
    CardiogramSpike,
    DeliverableWafer,
    EquipmentChip,
    GlobalItem,
    ModifiedFileItem,
    RosterMember,
    SessionAnomaly,
    SessionSummary,
    SessionTurn,
    TmpDraftFile,
    TokenStats,
    TurnTriggeredSkill,
    WorkspaceNode,
    display_path,
    expand_home_path,
    fmt_time_ago,
    line_count,
    now_scanned_at,
    parse_iso_timestamp,
    read_excerpt,
    safe_load_json,
    scrub_sensitive_text,
    slugify_id,
    to_file_url,
    ts_to_iso,
    ts_to_local_hhmm,
    uri_to_path,
)

_LOG = logging.getLogger(__name__)


_SETTINGS_FAST_LOCK = threading.Lock()
_SETTINGS_FAST_CACHE: Dict[Tuple[str, str, Tuple[str, ...]], Tuple[Tuple[Tuple[int, int, int, int], ...], Any]] = {}
_SETTINGS_ENV_KEYS = (
    "AGENT_LENS_CODE_ROOT",
    "AGENT_LENS_STORE_DIR",
    "AGENT_LENS_BACKUP_ROOT",
    "AGENT_LENS_HOST",
    "AGENT_LENS_PORT",
    "AGENT_LENS_WEB_PORT",
    "LENS_WEB_PORT",
    "GITHUB_TOKEN",
)


def _lazy_load_settings(**kwargs: Any) -> Any:
    patched_ls = globals().get("load_settings")
    if patched_ls is not None:
        return patched_ls(**kwargs)
    if set(kwargs.keys()) <= {"home_dir", "cli_overrides"}:
        cli_ov = kwargs.get("cli_overrides")
        if cli_ov is None or (isinstance(cli_ov, dict) and set(cli_ov.keys()) <= {"code_root"}):
            h_raw = kwargs.get("home_dir")
            h_str = str(h_raw) if h_raw is not None else str(pathlib.Path.home())
            cr_val = cli_ov.get("code_root") if isinstance(cli_ov, dict) else None
            cr_str = str(cr_val) if cr_val is not None else ""
            env_sig = tuple(os.environ.get(k, "") for k in _SETTINGS_ENV_KEYS)
            cfg_dir = os.path.join(h_str, ".config")
            al_dir = os.path.join(cfg_dir, "agent-lens")
            sp_str = os.path.join(al_dir, "settings.json")
            sig = (_fast_stat_sig_str(cfg_dir), _fast_stat_sig_str(al_dir), _fast_stat_sig_str(sp_str))
            can_cache = all(s != _ERR_STAT and (s == _MISSING_STAT or s[3] == 1) for s in sig)
            if can_cache:
                skey = (h_str, cr_str, env_sig)
                with _SETTINGS_FAST_LOCK:
                    shit = _SETTINGS_FAST_CACHE.get(skey)
                if shit is not None and shit[0] == sig:
                    return shit[1]
                from .settings import load_settings as _ls
                cfg_obj = _ls(**kwargs)
                read_ok = True
                if sig[2] != _MISSING_STAT:
                    try:
                        raw_sp = json.loads(pathlib.Path(sp_str).read_text(encoding="utf-8", errors="replace"))
                        if not isinstance(raw_sp, dict):
                            read_ok = False
                    except (OSError, json.JSONDecodeError, ValueError):
                        read_ok = False
                if read_ok:
                    sig2 = (_fast_stat_sig_str(cfg_dir), _fast_stat_sig_str(al_dir), _fast_stat_sig_str(sp_str))
                    if sig2 == sig:
                        with _SETTINGS_FAST_LOCK:
                            if len(_SETTINGS_FAST_CACHE) >= 32:
                                _SETTINGS_FAST_CACHE.clear()
                            _SETTINGS_FAST_CACHE[skey] = (sig, cfg_obj)
                return cfg_obj
    from .settings import load_settings as _ls
    return _ls(**kwargs)


def _lazy_run_audit(**kwargs: Any) -> List[Dict[str, Any]]:
    from .audit import run_audit as _ra
    return _ra(**kwargs)


@lru_cache(maxsize=512)
def _cached_analyze_command_risk(cmd: str, truncated: bool) -> Dict[str, Any]:
    from .command_risk import analyze_command_risk as _acr
    return _acr(cmd, truncated=truncated)


def _lazy_analyze_command_risk(cmd: str, *, truncated: bool = False) -> Dict[str, Any]:
    res = _cached_analyze_command_risk(cmd, bool(truncated))
    out = dict(res)
    if isinstance(res.get("signals"), list):
        out["signals"] = list(res["signals"])
    if isinstance(res.get("reasons"), list):
        out["reasons"] = list(res["reasons"])
    return out


def _lazy_deepcopy(obj: Any) -> Any:
    if not isinstance(obj, (dict, list, tuple, set)):
        return obj
    if isinstance(obj, tuple) and type(obj) is not tuple:
        import copy
        return copy.deepcopy(obj)
    if isinstance(obj, dict) and type(obj) not in (dict, Counter):
        import copy
        return copy.deepcopy(obj)
    root: Any = Counter() if isinstance(obj, Counter) else ({} if isinstance(obj, dict) else ([] if isinstance(obj, list) else None))
    if root is None:
        if isinstance(obj, set):
            return set(obj)
        return tuple(_lazy_deepcopy(x) for x in obj)
    stack: List[Tuple[Any, Any]] = [(obj, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, dict):
            for k, v in src.items():
                tv = type(v)
                if tv is dict:
                    nv: Any = {}
                    dst[k] = nv
                    stack.append((v, nv))
                elif tv is list:
                    nv = []
                    dst[k] = nv
                    stack.append((v, nv))
                elif tv is Counter:
                    nv = Counter()
                    dst[k] = nv
                    stack.append((v, nv))
                elif tv is set:
                    dst[k] = set(v)
                elif tv is tuple:
                    dst[k] = tuple(_lazy_deepcopy(x) for x in v)
                elif isinstance(v, (dict, list, tuple, set)):
                    import copy
                    dst[k] = copy.deepcopy(v)
                else:
                    dst[k] = v
        else:
            for v in src:
                tv = type(v)
                if tv is dict:
                    nv = {}
                    dst.append(nv)
                    stack.append((v, nv))
                elif tv is list:
                    nv = []
                    dst.append(nv)
                    stack.append((v, nv))
                elif tv is Counter:
                    nv = Counter()
                    dst.append(nv)
                    stack.append((v, nv))
                elif tv is set:
                    dst.append(set(v))
                elif tv is tuple:
                    dst.append(tuple(_lazy_deepcopy(x) for x in v))
                elif isinstance(v, (dict, list, tuple, set)):
                    import copy
                    dst.append(copy.deepcopy(v))
                else:
                    dst.append(v)
    return root


def _parse_cache_get_many(
    home_dir: pathlib.Path,
    namespace: str,
    version: str,
    items: Sequence[Tuple[str, Any]],
) -> Dict[str, Any]:
    if not items:
        return {}
    try:
        from . import parse_cache as _pc
        fn = getattr(_pc, "cache_get_many", None)
        if callable(fn):
            return fn(namespace, items, home=home_dir, version=version)
    except Exception as exc:
        _LOG.debug("parse_cache cache_get_many fallback: %s", exc)
    out: Dict[str, Any] = {}
    for ck, sig in items:
        val = parse_cache_get(home_dir, namespace, version, ck, sig)
        if val is not None:
            out[ck] = val
    return out


def _parse_cache_put_many(
    home_dir: pathlib.Path,
    namespace: str,
    version: str,
    items: Sequence[Tuple[str, Any, Any]],
) -> None:
    if not items:
        return
    try:
        from . import parse_cache as _pc
        fn = getattr(_pc, "cache_put_many", None)
        if callable(fn):
            fn(namespace, items, home=home_dir, version=version)
            return
    except Exception as exc:
        _LOG.debug("parse_cache cache_put_many fallback: %s", exc)
    for ck, sig, val in items:
        parse_cache_put(home_dir, namespace, version, ck, sig, val)


def _try_native_scan_transcripts_lite(
    home_dir: pathlib.Path,
    entries: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Dict[str, Any]]]:
    if not entries:
        return {}
    raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if raw_off and raw_off not in ("0", "false", "no"):
        return None
    try:
        from . import _native as _nat
    except ImportError:
        return None
    fn = getattr(_nat, "scan_transcripts_lite", None)
    if not callable(fn):
        return None
    try:
        path_specs = [(str(e["path"]), bool(e.get("is_child", False))) for e in entries]
        res_list = fn(path_specs, home_dir=home_dir)
        if not isinstance(res_list, list) or len(res_list) != len(entries):
            return None
        out: Dict[str, Dict[str, Any]] = {}
        for ent, rec in zip(entries, res_list):
            if isinstance(rec, dict) and not rec.get("ioError"):
                out[str(ent["key"])] = rec
        return out
    except Exception as exc:
        _LOG.debug("native scan_transcripts_lite fallback: %s", exc)
        return None


def __getattr__(name: str) -> Any:
    if name == "run_audit":
        from .audit import run_audit
        return run_audit
    if name == "analyze_command_risk":
        from .command_risk import analyze_command_risk
        return analyze_command_risk
    if name in (
        "_read_git_branch",
        "build_skill_lookup",
        "estimate_skill_preload_tokens",
        "estimate_tokens",
        "iter_skills_from_manifest",
        "scan_configured_hooks",
        "scan_global_baseline",
        "scan_workspaces",
    ):
        from . import config_scanner
        return getattr(config_scanner, name)
    if name in ("get_external_session_detail", "scan_external_session_summaries"):
        from . import external_sessions
        return getattr(external_sessions, name)
    if name in ("load_official_plugins_index", "resolve_skill_origin"):
        from . import origin
        return getattr(origin, name)
    if name in ("LensSettings", "load_settings"):
        from . import settings
        return getattr(settings, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

APP_SUBDIRS = ("antigravity", "antigravity-cli", "antigravity-ide")
MAX_TRANSCRIPT_LINE_BYTES = 512 * 1024
FULL_TRANSCRIPT_BYTE_BUDGET = 64 * 1024 * 1024
MAX_FULL_TRANSCRIPT_LINE_BYTES = 4 * 1024 * 1024
MAX_CHILD_TRANSCRIPTS_TO_SCAN = 64

_FULL_STEP_INDEX_BYTES_RE = re.compile(rb'"step_index"\s*:\s*(\d+)')
_BG_CMD_QUOTED_START_RE = re.compile(r"\bCommand\s+([`\"'])", re.I)
_BG_CMD_AFTER_HEAD_RE = re.compile(r"Command\s+exited\s+with\s+code\s+-?\d+\s*[:\-]\s*", re.I)
_BG_CMD_FIELD_RE = re.compile(r"(?:^|\b)(?:commandline|command)\s*[=:]\s*([^\n;]+)", re.I)
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_CONNECTED_FOLDERS_RE = re.compile(r"connected the following local folders[^:\n]*:\s*\[([^\]]+)\]", re.I)
_MENTION_RE = re.compile(r"^@([a-zA-Z0-9_-]+)")
_SLASH_CMD_RE = re.compile(r"^(/[a-zA-Z0-9_-]+)")
_SKILL_PATH_RE = re.compile(r"([A-Za-z0-9_.-]+)/SKILL\.md$", re.I)
_ANTIGRAVITY_WORKTREE_RE = re.compile(r"/.gemini/antigravity/worktrees/([^/]+)(?:/|$)")
_ANTIGRAVITY_WORKTREE_REL_RE = re.compile(r"/.gemini/antigravity/worktrees/([^/]+)/([^/]+)/(.+)$")
_CONTROL_PLANE_WORKTREE_URI_RE = re.compile(r"/worktrees/[0-9a-f]{12}/([A-Za-z0-9][A-Za-z0-9._-]*)(?:/|$)")
_CONTROL_PLANE_WORKTREE_REL_RE = re.compile(r"/worktrees/[0-9a-f]{12}/([A-Za-z0-9][A-Za-z0-9._-]*)/(.+)$")
_BOUNTY_PROMPT_ID_RE = re.compile(r"\bBOUNTY_ID[=:\s]+([A-Za-z0-9][A-Za-z0-9._-]*)\b")
_BOUNTY_TAG_RE = re.compile(r"^bounty:([A-Za-z0-9][A-Za-z0-9._-]{0,63})$")
_BOUNTY_RAW_TAG_BYTES_RE = re.compile(rb"bounty:([A-Za-z0-9][A-Za-z0-9._-]{0,63})")
_BOUNTY_TITLE_BRACKET_RE = re.compile(r"^\[([A-Za-z0-9][A-Za-z0-9._-]{0,63})\](?:\s+|$)")
_EXIT_CODE_RE = re.compile(r"Command exited with code\s+(-?\d+)", re.IGNORECASE)
_WS_COLLAPSE_RE = re.compile(r"\s+")
_HEX_OR_NUM_RE = re.compile(r"\b(?:0x[0-9a-fA-F]+|\d{4,})\b")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*$")

_WRITE_TOOL_NAMES = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
_READ_FILE_TOOL_NAMES = {"read_file", "view_file", "view_file_outline", "view_code_item", "load_file"}
_UI_PROGRESS_PSEUDO_TOOLS = {"update_focus", "update_steps", "task_boundary"}
_SKILL_MOUNT_PATH_TOKENS = ("/.agents/skills/", "/skill-store/", "/.gemini/config/plugins/", "/.gemini/antigravity/plugins/", "/.gemini/extensions/", "/.claude/skills/", "/.codex/skills/")
_ARTIFACT_LABELS = {"walkthrough.md": "Walkthrough (walkthrough.md)", "implementation_plan.md": "Implementation Plan (implementation_plan.md)", "task.md": "Task Checklist (task.md)"}
_TRANSPORT_NOISE = ("unexpected eof", "stream reading error", "http 503", "status 503", "503 service unavailable", "service unavailable", "econnreset", "connection reset by peer", "broken pipe", "rate limit", "http 429", "too many requests")
_SANDBOX_NOISE = (".gitconfig-work", "bypasssandbox")
_EXPLORE_PROBE_NOISE = ("file does not exist", "path does not exist", "no such file or directory", "does not exist in workspace")
_PERMISSION_PATTERNS = ("permission denied", "operation not permitted", "sandbox-exec", "sandbox_operation_not_permitted", "blocked by hook", '"decision": "deny"', '"decision":"deny"', "force_ask", "csrf_origin_forbidden", "path_outside_allowlist", "protected path", "read-only file system", "eacces", "eperm")
_TIMEOUT_PATTERNS = ("timed out", "idle timeout", "timeout expired", "deadline exceeded", "runner_timeout", "runner_idle_timeout", "gate_timeout")
_TIMEOUT_SIGNALS = ("timed out", "timeout", "deadline", "sigterm", "sigkill", "terminated", "killed", "signal")
_BENIGN_TRACEBACKS = ("traceback (most recent call last)", "syntaxerror:", "indentationerror:", "nameerror:", "typeerror:", "attributeerror:", "assertionerror")
_BENIGN_SINGLE_CMDS = frozenset({"grep", "egrep", "fgrep", "rg", "test", "[", "[[", "which", "lsof", "pgrep"})
_GATE_TEST_PASS_KWS = ("merge_gate.sh", "unittest", "pytest", "tsc", "npm run build", "npm --prefix web run build", "npm --prefix web run typecheck")
_GIT_OPT_WITH_VALUE = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix"})
_BENIGN_OUTPUT_FILLERS = frozenset({"echo", "printf", "true", ":", "cd", "pushd", "popd", "export"})
_ERR_TOKENS = ("error", "fail", "exception", "traceback", "assert", "cannot", "fatal", "denied", "not permitted", "timed out", "timeout", "blocked", "ts2", "eacces", "eperm")
_NOISE_LINE_PREFIXES = ("Created At:", "Completed At:", "Command exited with code", "Command output:", "<SYSTEM_MESSAGE>", "</SYSTEM_MESSAGE>", "[Message] timestamp=")
_DIAG_PRIORITY = {"none": 0, "benign": 1, "permission": 2, "timeout": 3, "error": 4}

_TRANSCRIPT_SIGNAL_CACHE: Dict[str, Tuple[int, int, str, Dict[str, Any]]] = {}
_STORE_CACHE_LOCK = threading.Lock()
_PARSED_TRANSCRIPT_CACHE: Dict[Tuple[Any, ...], Tuple[Tuple[Any, ...], Dict[str, Any]]] = {}
_FS_BRAIN_ROW_CACHE: Dict[Tuple[str, str], Tuple[Any, Optional[Dict[str, Any]]]] = {}
_DB_ROWS_CACHE: Dict[str, Tuple[Any, bool, Dict[str, Dict[str, Any]]]] = {}
_HEALTH_CACHE: Dict[str, Tuple[Any, Tuple[Tuple[str, int, Tuple[int, int], Tuple[int, int], Tuple[int, int], Tuple[int, int]], ...], Tuple[bool, int, int]]] = {}
_LAST_GOOD_DB_ROWS_BY_PATH: Dict[str, List[Dict[str, Any]]] = {}
_AUDIT_CACHE: Dict[Any, Tuple[Any, float, List[Dict[str, Any]]]] = {}
_SNAPSHOT_CACHE: Dict[Any, Tuple[Any, float, List[str], Dict[str, Any]]] = {}
_SESSION_DETAIL_CACHE: Dict[Any, Tuple[Any, float, List[str], Dict[str, Any]]] = {}
# These projections depend on how conflicting client status reports are merged.
_DB_ROWS_VERSION = "v3"
_DETAIL_DISK_VERSION = "v5"
_TELEMETRY_DISK_VERSION = "v2"
_CONFIG_TELEMETRY_CACHE: Dict[Any, Tuple[Any, float, Dict[str, Any]]] = {}
_MAX_TRANSCRIPT_CACHE, _MAX_BRAIN_CACHE, _MAX_RESP_CACHE = 1024, 2048, 64
_AUDIT_TTL, _SNAP_TTL, _DETAIL_TTL, _TELEMETRY_TTL = 3.0, 1.5, 2.0, 60.0
_PROMPT_SKILL_TOKEN_RE = re.compile(r"(?:^|[\s(])[@/]([A-Za-z0-9][A-Za-z0-9_.-]{1,63})\b(?![/\\])")
_COMPUTER_USE_MENTION_RE = re.compile(r"(?:^|[\s(])@computer[\s_-]+use\b", re.I)
_PREACTIVATED_BLOCK_RE = re.compile(r"<(?:preactivated_skills|user_selected_skills)>(.*?)</(?:preactivated_skills|user_selected_skills)>", re.S | re.I)
_PREACTIVATED_TOKEN_RE = re.compile(r"(?:\bname\s*[:=]\s*[\"']?([A-Za-z0-9_.:-]+)|^[\s*-]*((?:user|system|plugin):[A-Za-z0-9_.-]+))", re.M | re.I)
_XML_WRAPPER_TAG_RE = re.compile(r"</?(?:USER_REQUEST|SYSTEM_MESSAGE|EPHEMERAL_MESSAGE|ADDITIONAL_METADATA|memory|preactivated_skills|user_selected_skills)[^>]*>", re.I)


def _scrub_display_prefix(raw: str, max_len: int = 120) -> str:
    """Scrub a bounded command prefix for short display fields without burning CPU on multi-KB heredocs."""
    if not raw:
        return ""
    if len(raw) <= 2048:
        return scrub_sensitive_text(raw)[:max_len]
    budget = max(max_len * 8, 1024)
    # Extend past any partial token/secret near budget so slicing never exposes half a token
    end = budget
    n_r = len(raw)
    while end < n_r and end < budget + 512 and raw[end] not in (" ", "\t", "\n", "\r", ";", "|", "&", ")", "}", "]"):
        end += 1
    return scrub_sensitive_text(raw[:end])[:max_len]


def _clean_step_preview(raw: Any, max_len: int = 180) -> str:
    raw_s = str(raw or "")
    if not raw_s.strip():
        return ""
    head = raw_s[:16384] if len(raw_s) > 16384 else raw_s
    txt = _XML_WRAPPER_TAG_RE.sub(" ", head).strip()
    if not txt:
        return ""
    if "-----BEGIN " in txt:
        scrubbed_txt = scrub_sensitive_text(txt)
        for ln in scrubbed_txt.splitlines():
            s = _WS_COLLAPSE_RE.sub(" ", ln).strip()
            if not s or s.startswith(_NOISE_LINE_PREFIXES) or s.startswith(("===", "---", "<")):
                continue
            return s[:max_len]
        return _WS_COLLAPSE_RE.sub(" ", scrubbed_txt).strip()[:max_len]

    lines_head = txt.splitlines()
    cand_budget = max(max_len * 8, 1024)
    for idx_ln, ln in enumerate(lines_head[:48]):
        s_raw = _WS_COLLAPSE_RE.sub(" ", ln).strip()
        if not s_raw or s_raw.startswith(_NOISE_LINE_PREFIXES) or s_raw.startswith(("===", "---", "<")):
            continue
        chunk = ln
        # Include immediate continuation lines when line ends with `\` or has an unclosed quote/container
        if idx_ln + 1 < len(lines_head) and (
            ln.rstrip().endswith("\\")
            or (ln.count('"') % 2 == 1)
            or (ln.count("'") % 2 == 1)
            or ln.lstrip().startswith(("{", "["))
        ):
            chunk = "\n".join(lines_head[idx_ln : idx_ln + 4])
        if len(chunk) > cand_budget:
            end_c = cand_budget
            n_c = len(chunk)
            while end_c < n_c and end_c < cand_budget + 512 and chunk[end_c] not in (" ", "\t", "\n", "\r", ";", "|", "&", ")", "}", "]"):
                end_c += 1
            chunk = chunk[:end_c]
        scrubbed = scrub_sensitive_text(chunk)
        for sln in scrubbed.splitlines():
            s = _WS_COLLAPSE_RE.sub(" ", sln).strip()
            if not s or s.startswith(_NOISE_LINE_PREFIXES) or s.startswith(("===", "---", "<")):
                continue
            return s[:max_len]
        return _WS_COLLAPSE_RE.sub(" ", scrubbed).strip()[:max_len]

    scrubbed_fb = scrub_sensitive_text(txt[:cand_budget])
    return _WS_COLLAPSE_RE.sub(" ", scrubbed_fb).strip()[:max_len]


def _extract_tool_preview(tname: str, targs: Mapping[str, Any], home_dir: Optional[pathlib.Path] = None) -> str:
    def _fmt_p(raw_p: str) -> str:
        sp = raw_p.strip()
        if home_dir is not None and sp.startswith("/"):
            return display_path(pathlib.Path(sp), home_dir)
        return sp

    if tname == "grep_search":
        q = _as_str(targs.get("Query") or targs.get("query")).strip()
        sp = _fmt_p(_as_str(targs.get("SearchPath") or targs.get("path")))
        return _clean_step_preview(f"{q} in {sp}" if (q and sp) else (q or sp), 160)
    if tname in ("find_by_name", "find_folders"):
        pat = _as_str(targs.get("Pattern") or targs.get("FolderPattern") or targs.get("FilePattern")).strip()
        sd = _fmt_p(_as_str(targs.get("SearchDirectory") or "").strip())
        return _clean_step_preview(f"{pat} in {sd}" if (pat and sd) else (pat or sd), 160)
    if tname == "list_dir":
        return _clean_step_preview(_fmt_p(_as_str(targs.get("DirectoryPath") or targs.get("path"))), 160)
    if tname == "connect_folders":
        p_arg = unquote_arg(targs.get("Paths"))
        if isinstance(p_arg, list) and p_arg:
            return _clean_step_preview(", ".join(_fmt_p(str(x)) for x in p_arg[:3]), 160)
        return _clean_step_preview(_as_str(targs.get("explanation")) or "Check connected folders", 160)
    if tname in ("lookup_skills", "get_skill_resources"):
        raw_sk = unquote_arg(targs.get("skill_names") or targs.get("skillNames")) if tname == "lookup_skills" else _as_str(targs.get("name") or targs.get("skill_name"))
        if isinstance(raw_sk, list) and raw_sk:
            return _clean_step_preview(", ".join(str(x) for x in raw_sk[:4]), 160)
        if isinstance(raw_sk, str) and raw_sk.strip():
            return _clean_step_preview(raw_sk, 160)
    if tname == "open_app":
        return _clean_step_preview(_as_str(targs.get("AppName")) or _as_str(targs.get("explanation")), 160)
    if tname in ("click", "double_click", "triple_click", "right_click", "middle_click", "move"):
        xv, yv = targs.get("x"), targs.get("y")
        exp = _as_str(targs.get("explanation")).strip()
        coord = f"({xv}, {yv})" if (xv is not None and yv is not None) else ""
        return _clean_step_preview(f"{coord} {exp}".strip() or coord, 160)
    if tname == "type":
        return _clean_step_preview(_as_str(targs.get("text")) or _as_str(targs.get("explanation")), 120)
    if tname in ("hotkey", "press_key"):
        ks = unquote_arg(targs.get("keys")) if tname == "hotkey" else _as_str(targs.get("key"))
        k_str = "+".join(str(k) for k in ks) if isinstance(ks, list) else str(ks or "")
        return _clean_step_preview(k_str or _as_str(targs.get("explanation")), 120)
    if tname == "search":
        qs = unquote_arg(targs.get("queries"))
        if isinstance(qs, list) and qs:
            return _clean_step_preview(" | ".join(str(x) for x in qs[:2]), 160)
    if tname == "browse":
        us = unquote_arg(targs.get("urls"))
        if isinstance(us, list) and us:
            return _clean_step_preview(str(us[0]), 160)
    if tname in ("ask_question", "ask_user"):
        qs_l = unquote_arg(targs.get("questions"))
        if isinstance(qs_l, list) and qs_l and isinstance(qs_l[0], Mapping):
            q0 = _as_str(qs_l[0].get("question")).strip()
            if q0:
                return _clean_step_preview(q0, 160)
    for fk in ("TaskStatus", "TaskName", "Focus", "Summary", "explanation", "Description", "intent", "query", "title", "reason"):
        if (fv := _as_str(targs.get(fk)).strip()):
            return _clean_step_preview(fv, 160)
    return ""


_MISSING_STAT: Tuple[int, int, int, int] = (0, 0, 0, 0)
_ERR_STAT: Tuple[int, int, int, int] = (-1, -1, -1, 0)


_CUR_EUID = os.geteuid() if hasattr(os, "geteuid") else -1


def _st_is_readable(ps: str, st: os.stat_result) -> int:
    is_d = stat.S_ISDIR(st.st_mode)
    if _CUR_EUID > 0 and st.st_uid == _CUR_EUID:
        need = 0o500 if is_d else 0o400
        return 1 if (st.st_mode & need) == need else 0
    return 1 if os.access(ps, (os.R_OK | os.X_OK) if is_d else os.R_OK) else 0


def _fast_stat_sig_str(ps: str) -> Tuple[int, int, int, int]:
    try:
        st = os.stat(ps)
        md = st.st_mode
        if _CUR_EUID > 0 and st.st_uid == _CUR_EUID:
            need = 0o500 if ((md & 0o170000) == 0o040000) else 0o400
            rd = 1 if (md & need) == need else 0
        else:
            rd = _st_is_readable(ps, st)
        return st.st_mtime_ns, st.st_size, md, rd
    except FileNotFoundError:
        return _MISSING_STAT
    except OSError:
        return _ERR_STAT


def _fast_stat_sig(p: pathlib.Path) -> Tuple[int, int, int, int]:
    return _fast_stat_sig_str(str(p))


def _fast_paths_sig(
    paths: Sequence[str],
    *,
    home_dir: Optional[pathlib.Path] = None,
) -> Tuple[Tuple[str, int, int, int, int], ...]:
    if not paths:
        return ()
    raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if len(paths) >= 2048 and not (raw_off and raw_off not in ("0", "false", "no")):
        try:
            from . import _native as _nat
            fn = getattr(_nat, "stat_verify_batch", None)
            if callable(fn):
                got_list = fn(paths, follow_symlinks=True, realpath=False, check_readable=True, home_dir=home_dir)
                if isinstance(got_list, list) and len(got_list) == len(paths):
                    out_nat: List[Tuple[str, int, int, int, int]] = []
                    valid_nat = True
                    for p, g in zip(paths, got_list):
                        if g is None:
                            out_nat.append((p, 0, 0, 0, 0))
                        elif len(g) >= 7:
                            out_nat.append((p, int(g[2]), int(g[3]), int(g[5]), int(g[6])))
                        else:
                            valid_nat = False
                            break
                    if valid_nat:
                        return tuple(out_nat)
        except Exception as exc:
            _LOG.debug("Native stat_verify_batch(check_readable=True) fallback: %s", exc)
    out: List[Tuple[str, int, int, int, int]] = []
    _stat = os.stat
    euid = _CUR_EUID
    for p in paths:
        try:
            st = _stat(p)
            md = st.st_mode
            if euid > 0 and st.st_uid == euid:
                need = 0o500 if ((md & 0o170000) == 0o040000) else 0o400
                rd = 1 if (md & need) == need else 0
            else:
                rd = _st_is_readable(p, st)
            out.append((p, st.st_mtime_ns, st.st_size, md, rd))
        except FileNotFoundError:
            out.append((p, 0, 0, 0, 0))
        except OSError:
            out.append((p, -1, -1, -1, 0))
    return tuple(out)


def _fast_paths_sig_matches(expected: Sequence[Tuple[str, int, int, int, int]]) -> bool:
    """Zero-allocation stat+mode+readability check against a previously recorded `_fast_paths_sig` tuple."""
    _stat = os.stat
    _lstat = os.lstat
    euid = _CUR_EUID
    for p, exp_mt, exp_sz, exp_md, exp_rd in expected:
        try:
            st = _lstat(p) if ((exp_md & 0o170000) == 0o100000) else _stat(p)
            md = st.st_mode
            if st.st_mtime_ns != exp_mt or st.st_size != exp_sz or md != exp_md:
                return False
            if euid > 0 and st.st_uid == euid:
                need = 0o500 if ((md & 0o170000) == 0o040000) else 0o400
                rd = 1 if (md & need) == need else 0
            else:
                rd = _st_is_readable(p, st)
            if rd != exp_rd:
                return False
        except FileNotFoundError:
            if exp_mt != 0 or exp_sz != 0 or exp_md != 0 or exp_rd != 0:
                return False
        except OSError:
            if exp_mt != -1 or exp_sz != -1 or exp_md != -1 or exp_rd != 0:
                return False
    return True


def _compile_tel_stat_plan(
    w_sigs: Sequence[Tuple[str, int, int, int, int]],
    home_dir: Optional[pathlib.Path] = None,
) -> Any:
    if len(w_sigs) < 128:
        return None
    raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if raw_off and raw_off not in ("0", "false", "no"):
        return None
    try:
        from . import _native as _nat
        fn = getattr(_nat, "compile_stat_verify_plan", None)
        if not callable(fn):
            return None
        return fn(
            [r[0] for r in w_sigs],
            exp_mtime_ns=[r[1] for r in w_sigs],
            exp_size=[r[2] for r in w_sigs],
            exp_mode=[r[3] for r in w_sigs],
            exp_rd=[r[4] for r in w_sigs],
            use_lstat_for_reg=True,
            allow_err_match=True,
            home_dir=home_dir,
        )
    except Exception as exc:
        _LOG.debug("compile_stat_verify_plan fallback: %s", exc)
        return None


def _verify_tel_stat_plan(
    plan: Any,
    w_sigs: Sequence[Tuple[str, int, int, int, int]],
    home_dir: Optional[pathlib.Path] = None,
) -> bool:
    if plan is not None:
        raw_off = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
        if not (raw_off and raw_off not in ("0", "false", "no")):
            try:
                from . import _native as _nat
                fn = getattr(_nat, "verify_stat_plan", None)
                if callable(fn):
                    res = fn(plan, home_dir=home_dir)
                    if res is not None:
                        return bool(res)
            except Exception as exc:
                _LOG.debug("verify_stat_plan fallback: %s", exc)
    return _fast_paths_sig_matches(w_sigs)


def _clone_telemetry_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Fast exact deep copy for `get_config_usage_telemetry`'s 3-level JSON dict."""
    out: Dict[str, Any] = {}
    for k, v in payload.items():
        if isinstance(v, dict):
            sub: Dict[str, Any] = {}
            for sk, sv in v.items():
                if isinstance(sv, dict):
                    sub[sk] = {
                        kk: (list(vv) if isinstance(vv, list) else (dict(vv) if isinstance(vv, dict) else vv))
                        for kk, vv in sv.items()
                    }
                elif isinstance(sv, list):
                    sub[sk] = list(sv)
                else:
                    sub[sk] = sv
            out[k] = sub
        elif isinstance(v, list):
            out[k] = list(v)
        else:
            out[k] = v
    return out


def _readable_file_stat_sig(p: pathlib.Path) -> Optional[Tuple[str, int, int, int, int, int]]:
    ps = str(p)
    try:
        st = os.stat(ps)
        if not stat.S_ISREG(st.st_mode) or not _st_is_readable(ps, st):
            return None
        return (os.path.realpath(ps), int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), int(st.st_mode))
    except OSError:
        return None


def _optional_file_stat_sig(p: pathlib.Path) -> Tuple[Any, ...]:
    ps = str(p)
    try:
        st = os.stat(ps)
        return (os.path.realpath(ps), int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), int(st.st_mode), _st_is_readable(ps, st))
    except FileNotFoundError:
        return ("missing", 0, 0, 0, 0, 0, 0)
    except OSError:
        return ("err", -1, -1, -1, -1, -1, 0)


def _safe_is_dir(p: pathlib.Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


def _safe_is_file(p: pathlib.Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return False


def _lex_abs_norm(raw_path: str, home_dir: pathlib.Path) -> str:
    s = str(raw_path or "").strip()
    if not s:
        return ""
    if s.startswith("file://") and (up := uri_to_path(s)) is not None:
        s = str(up)
    s = s.replace("\\", "/")
    if s == "~" or s.startswith("~/"):
        s = str(home_dir) + s[1:]
    return os.path.normpath(s)


def _lex_variants(raw_path: str, home_dir: pathlib.Path) -> Tuple[str, ...]:
    base = _lex_abs_norm(raw_path, home_dir)
    if not base:
        return ()
    out = [base]
    if base.startswith(("/var/", "/tmp/", "/etc/")):
        out.append("/private" + base)
    elif base.startswith(("/private/var/", "/private/tmp/", "/private/etc/")):
        out.append(base[len("/private") :])
    return tuple(dict.fromkeys(out))


def _dir_prefix_variants(p: pathlib.Path, home_dir: pathlib.Path) -> Tuple[str, ...]:
    vals: List[str] = list(_lex_variants(str(p), home_dir))
    try:
        vals.extend(_lex_variants(os.path.realpath(str(p)), home_dir))
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return tuple(dict.fromkeys(vals))


def _has_dir_prefix(path_str: str, prefixes: Sequence[str]) -> bool:
    return any(path_str == pf or path_str.startswith(pf + "/") for pf in prefixes if pf)


def discover_local_skill_root_entries(
    home_dir: pathlib.Path,
    global_agents_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    gemini_dir: Optional[pathlib.Path] = None,
    settings: Any = None,
) -> List[Tuple[str, Tuple[str, ...]]]:
    cfg = settings or _lazy_load_settings(home_dir=home_dir)
    eff_gem = (gemini_dir or (home_dir / ".gemini")).expanduser()
    excl_reals: Set[str] = set()
    for ep in (cfg.store_dir, eff_gem, global_agents_dir, home_dir / ".claude", home_dir / ".codex"):
        try:
            excl_reals.add(os.path.realpath(str(ep)))
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    out: List[Tuple[str, Tuple[str, ...]]] = []
    seen_real: Set[str] = set()

    def _add_root(cand: pathlib.Path) -> None:
        if not _safe_is_dir(cand):
            return
        try:
            rp = os.path.realpath(str(cand))
        except OSError:
            return
        if not rp or rp in seen_real or any(rp == ex or rp.startswith(ex + os.sep) for ex in excl_reals if ex):
            return
        seen_real.add(rp)
        out.append((rp, _dir_prefix_variants(cand, home_dir)))

    for raw_r in cfg.local_skill_roots:
        _add_root(expand_home_path(raw_r, home_dir))

    sdirs = [
        global_agents_dir / "skills",
        home_dir / ".codex" / "skills",
        *(pathlib.Path(ws["fullPath"]) / ".agents" / "skills" for ws in workspaces if ws.get("fullPath")),
    ]
    for sdir in sdirs:
        try:
            if not _safe_is_dir(sdir):
                continue
            for ent in sdir.iterdir():
                if ent.is_symlink():
                    cur = ent.resolve()
                    for _ in range(5):
                        if (cur / ".git").exists():
                            _add_root(cur)
                            break
                        if cur.parent == cur:
                            break
                        cur = cur.parent
        except OSError:
            continue

    if _safe_is_dir(cfg.store_dir):
        try:
            for ent in cfg.store_dir.iterdir():
                if ent.name.startswith(".") or not (sc := safe_load_json(ent / ".agent-lens-source.json")):
                    continue
                if str(sc.get("kind") or "").strip().lower() != "local" or not (raw_src := str(sc.get("source") or "").strip()):
                    continue
                src_p = expand_home_path(raw_src, home_dir)
                if not _safe_is_dir(src_p):
                    continue
                cur = src_p.resolve()
                git_root: Optional[pathlib.Path] = None
                for _ in range(5):
                    if (cur / ".git").exists():
                        git_root = cur
                        break
                    if cur.parent == cur:
                        break
                    cur = cur.parent
                _add_root(git_root or src_p)
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return out


def collect_manifest_skill_entrypoints(
    home_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    store_dir: pathlib.Path,
    session_workspaces: Sequence[WorkspaceNode] = (),
    global_agents_dir: Optional[pathlib.Path] = None,
    *,
    include_global: bool = True,
) -> Set[str]:
    store_prefs = _dir_prefix_variants(store_dir, home_dir)
    manifests: List[pathlib.Path] = []
    if include_global:
        manifests.append(gemini_dir / "config" / "skills.json")
    manifests.extend(
        pathlib.Path(ws["fullPath"]) / ".agents" / "skills.json"
        for ws in session_workspaces
        if ws.get("fullPath")
    )
    from .config_scanner import iter_skills_from_manifest
    out: Set[str] = set()
    for mp in manifests:
        if not _safe_is_file(mp):
            continue
        for _ms, md, _mpath in iter_skills_from_manifest(mp, mp.parent, home_dir, skip_symlinks=False):
            vars_md = _dir_prefix_variants(md / "SKILL.md", home_dir)
            if any(_has_dir_prefix(v, store_prefs) for v in vars_md):
                continue
            out.update(vars_md)
    eff_agents = global_agents_dir if global_agents_dir is not None else (home_dir / ".agents")
    mount_dirs: List[pathlib.Path] = []
    if include_global:
        mount_dirs.extend([
            eff_agents / "skills",
            home_dir / ".claude" / "skills",
            home_dir / ".codex" / "skills",
        ])
    mount_dirs.extend(
        pathlib.Path(ws["fullPath"]) / ".agents" / "skills"
        for ws in session_workspaces
        if ws.get("fullPath")
    )
    mount_dirs.extend(
        pathlib.Path(ws["fullPath"]) / ".claude" / "skills"
        for ws in session_workspaces
        if ws.get("fullPath")
    )
    for mdir in mount_dirs:
        if not _safe_is_dir(mdir):
            continue
        try:
            entries = list(mdir.iterdir())
        except OSError:
            continue
        for ent in entries:
            try:
                if not ent.is_symlink():
                    continue
                resolved_sk = ent.resolve() / "SKILL.md"
            except OSError:
                continue
            vars_sk = _dir_prefix_variants(resolved_sk, home_dir)
            if any(_has_dir_prefix(v, store_prefs) for v in vars_sk):
                continue
            out.update(vars_sk)
    return out


def collect_edited_path_variants(parsed_objs: Sequence[Optional[Mapping[str, Any]]], home_dir: pathlib.Path) -> Set[str]:
    edited: Set[str] = set()
    for p_obj in parsed_objs:
        if not p_obj:
            continue
        for wp in (p_obj.get("writeStats") or {}).keys():
            edited.update(_lex_variants(str(wp), home_dir))
        for rw in p_obj.get("repoWrites") or ():
            fp = rw.get("path") if isinstance(rw, Mapping) else rw
            if fp:
                edited.update(_lex_variants(str(fp), home_dir))
    return edited


def is_bare_skill_source_read(
    sr: Mapping[str, Any],
    *,
    local_skill_roots: Sequence[Tuple[str, Tuple[str, ...]]],
    manifest_entrypoints: Set[str],
    session_ws_prefixes: Sequence[str],
    edited_paths: Optional[Set[str]] = None,
    edited_paths_getter: Any = None,
    home_dir: pathlib.Path,
    store_prefixes: Sequence[str],
    gemini_prefixes: Sequence[str],
) -> bool:
    if str(sr.get("tool") or "") not in ("read_file", "view_file", "view_file_outline", "load_file") or bool(sr.get("isSkillFile")):
        return False
    if not local_skill_roots:
        return False
    fp_vars = _lex_variants(str(sr.get("path") or ""), home_dir)
    if not fp_vars:
        return False
    for fv in fp_vars:
        low_v = fv.lower()
        if (
            "/.agents/skills/" in low_v
            or "/.claude/skills/" in low_v
            or "/.codex/skills/" in low_v
            or "/.gemini/" in low_v
            or _has_dir_prefix(fv, store_prefixes)
            or _has_dir_prefix(fv, gemini_prefixes)
        ):
            return False
    matched_root_prefs: List[str] = []
    for _r_real, r_prefs in local_skill_roots:
        if any(_has_dir_prefix(fv, r_prefs) for fv in fp_vars):
            matched_root_prefs.extend(r_prefs)
    if not matched_root_prefs:
        return False
    eff_edited = edited_paths if edited_paths is not None else (edited_paths_getter() if callable(edited_paths_getter) else set())
    if any(fv in eff_edited for fv in fp_vars):
        return True
    if any(_has_dir_prefix(wp, matched_root_prefs) for wp in session_ws_prefixes):
        return True
    if not any(fv in manifest_entrypoints for fv in fp_vars):
        return True
    return False


def _paths_sig_matches(expected: Tuple[Tuple[str, int, int, int, int], ...]) -> bool:
    _stat = os.stat
    euid = _CUR_EUID
    for p, m, sz, md, rd in expected:
        try:
            st = _stat(p)
            cur_md = st.st_mode
            if st.st_mtime_ns != m or st.st_size != sz or cur_md != md:
                return False
            if euid > 0 and st.st_uid == euid:
                need = 0o500 if ((cur_md & 0o170000) == 0o040000) else 0o400
                cur_rd = 1 if (cur_md & need) == need else 0
            else:
                cur_rd = _st_is_readable(p, st)
            if cur_rd != rd:
                return False
        except FileNotFoundError:
            if m != 0 or sz != 0 or md != 0 or rd != 0:
                return False
        except OSError:
            return False
    return True


def clear_transcript_signal_cache() -> None:
    _TRANSCRIPT_SIGNAL_CACHE.clear()
    with _STORE_CACHE_LOCK:
        for c in (_PARSED_TRANSCRIPT_CACHE, _FS_BRAIN_ROW_CACHE, _HEALTH_CACHE, _SNAPSHOT_CACHE, _SESSION_DETAIL_CACHE, _CONFIG_TELEMETRY_CACHE):
            c.clear()


def invalidate_session_store_caches() -> None:
    with _STORE_CACHE_LOCK:
        for c in (_DB_ROWS_CACHE, _HEALTH_CACHE, _LAST_GOOD_DB_ROWS_BY_PATH, _AUDIT_CACHE, _SNAPSHOT_CACHE, _SESSION_DETAIL_CACHE, _CONFIG_TELEMETRY_CACHE):
            c.clear()
    with _SETTINGS_FAST_LOCK:
        _SETTINGS_FAST_CACHE.clear()


def cached_run_audit(
    *,
    home_dir: pathlib.Path,
    code_root: pathlib.Path,
    global_agents_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    settings: Any = None,
    workspace_filter: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    full_ws_key = tuple((str(ws["id"]), os.path.normpath(str(ws["fullPath"]))) for ws in workspaces)
    full_ck = (str(home_dir), str(code_root), str(global_agents_dir), str(gemini_dir), full_ws_key)
    with _STORE_CACHE_LOCK:
        full_hit = _AUDIT_CACHE.get(full_ck)
    if full_hit is not None and (time.monotonic() - full_hit[1]) < _AUDIT_TTL and _paths_sig_matches(full_hit[0]):
        return [] if not full_hit[2] else _lazy_deepcopy(full_hit[2])

    base_watched = [
        str(home_dir), str(global_agents_dir / "skills"), str(home_dir / ".codex" / "skills"), str(home_dir / ".claude" / "skills"),
        *(str(gemini_dir / s) for s in ("config", "config/config.json", "config/skills.json", "config/mcp_config.json", "antigravity/mcp_config.json", "config/projects")),
    ]

    filter_ids: Optional[Tuple[str, ...]] = None
    target_workspaces: Sequence[WorkspaceNode] = workspaces
    if workspace_filter is not None:
        filter_ids = tuple(dict.fromkeys(str(w) for w in workspace_filter if str(w)))
        f_set = set(filter_ids)
        target_workspaces = [
            ws for ws in workspaces
            if str(ws.get("id") or "") in f_set or str(ws.get("fullPath") or "") in f_set
        ]

    watched = list(base_watched)
    ws_key = []
    for ws in target_workspaces:
        wp = pathlib.Path(ws["fullPath"])
        ws_key.append((str(ws["id"]), str(wp)))
        watched.extend([str(wp), str(wp / ".agents" / "skills"), str(wp / ".agents" / "skills.json"), str(wp / ".claude" / "skills")])
    ck = (
        full_ck
        if filter_ids is None
        else (str(home_dir), str(code_root), str(global_agents_dir), str(gemini_dir), ("scoped", filter_ids, tuple(ws_key)))
    )
    if filter_ids is not None:
        with _STORE_CACHE_LOCK:
            hit = _AUDIT_CACHE.get(ck)
        if hit is not None and (time.monotonic() - hit[1]) < _AUDIT_TTL and _paths_sig_matches(hit[0]):
            return _lazy_deepcopy(hit[2])

    from .audit import run_audit as _run_audit
    if filter_ids is not None:
        try:
            findings = _run_audit(
                home_dir=home_dir,
                code_root=code_root,
                global_agents_dir=global_agents_dir,
                gemini_dir=gemini_dir,
                workspaces=workspaces,
                settings=settings,
                workspace_filter=filter_ids,
            )
        except TypeError:
            findings = _run_audit(
                home_dir=home_dir,
                code_root=code_root,
                global_agents_dir=global_agents_dir,
                gemini_dir=gemini_dir,
                workspaces=target_workspaces,
                settings=settings,
            )
    else:
        findings = _run_audit(
            home_dir=home_dir,
            code_root=code_root,
            global_agents_dir=global_agents_dir,
            gemini_dir=gemini_dir,
            workspaces=workspaces,
            settings=settings,
        )
    watched.extend(str(f["path"]) for f in findings if f.get("path"))
    sig = _fast_paths_sig(list(dict.fromkeys(watched)))
    with _STORE_CACHE_LOCK:
        if len(_AUDIT_CACHE) >= _MAX_RESP_CACHE:
            _AUDIT_CACHE.clear()
        _AUDIT_CACHE[ck] = (sig, time.monotonic(), _lazy_deepcopy(findings))
    return findings


def unquote_arg(value: Any) -> Any:
    if not isinstance(value, str) or not (s := value.strip()):
        return "" if isinstance(value, str) else value
    if s[0] in ('"', "{", "[", "t", "f", "n") or s[0].isdigit() or (s[0] == "-" and len(s) > 1 and s[1].isdigit()):
        try:
            return json.loads(s)
        except (json.JSONDecodeError, ValueError):
            pass_noop = s
    if s.startswith('"'):
        inner = s[1:-1] if (s.endswith('"') and not s.endswith('\\"') and len(s) >= 2) else s[1:]
        return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    return value


def _as_str(value: Any) -> str:
    u = unquote_arg(value)
    return "" if u is None else (u if isinstance(u, str) else json.dumps(u, ensure_ascii=False))


def _extract_user_request_full(text: str) -> Tuple[str, str, str]:
    if not text:
        return "", "", ""
    m = _USER_REQ_RE.search(text)
    body = (m.group(1) if m else text).strip()
    if not body:
        return "", "", ""
    summary = next((s[:110] for ln in body.splitlines() if (s := ln.strip()) and not s.startswith("<")), "")
    mc = _SLASH_CMD_RE.match(summary)
    return summary, body[:1200], (mc.group(1) if mc else "")


def _parse_workspace_uris(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    s = str(raw).strip()
    if s.startswith("["):
        try:
            if isinstance(arr := json.loads(s), list):
                return [str(x) for x in arr if x]
        except (json.JSONDecodeError, ValueError):
            return [s]
    return [s] if s else []


def _resolve_worktree_main_repo(cand: pathlib.Path, max_ascend: int = 6) -> Optional[pathlib.Path]:
    try:
        cur = cand.expanduser()
        if cur.is_file():
            cur = cur.parent
    except OSError:
        return None
    for _ in range(max_ascend + 1):
        ge = cur / ".git"
        try:
            if ge.is_dir():
                return None
            if ge.is_file():
                for ln in ge.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not ln.strip().lower().startswith("gitdir:"):
                        continue
                    if not (gd_raw := ln.strip().split(":", 1)[1].strip()):
                        return None
                    gd = pathlib.Path(gd_raw)
                    gd = pathlib.Path(os.path.realpath(str(gd if gd.is_absolute() else (cur / gd))))
                    if (cf := gd / "commondir").is_file() and (cr := cf.read_text(encoding="utf-8", errors="replace").strip()):
                        cp = pathlib.Path(cr)
                        cp = pathlib.Path(os.path.realpath(str(cp if cp.is_absolute() else (gd / cp))))
                        if cp.name == ".git":
                            return cp.parent
                    return gd.parent.parent.parent if (gd.parent.name == "worktrees" and gd.parent.parent.name == ".git") else None
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _precompute_ws_entries(workspaces: Sequence[WorkspaceNode]) -> List[Tuple[WorkspaceNode, str, str]]:
    out = []
    for ws in workspaces:
        wr = ws["fullPath"].rstrip("/")
        try:
            wreal = os.path.realpath(wr).rstrip("/")
        except OSError:
            wreal = wr
        out.append((ws, wr, wreal))
    return out


def _best_prefix_ws(paths: Sequence[pathlib.Path], ws_entries: Sequence[Tuple[WorkspaceNode, str, str]]) -> Optional[WorkspaceNode]:
    if not ws_entries or not paths:
        return None
    best, best_len = None, -1
    for p in paths:
        cr = str(p).rstrip("/")
        try:
            creal = os.path.realpath(cr).rstrip("/")
        except OSError:
            creal = cr
        for ws, wr, wreal in ws_entries:
            for cs, ws_s in ((cr, wr), (creal, wreal)):
                if ws_s and (cs == ws_s or cs.startswith(ws_s + "/")) and len(ws_s) > best_len:
                    best, best_len = ws, len(ws_s)
    return best


def _match_workspace(uri_or_paths: Sequence[str], workspaces: Sequence[WorkspaceNode], _ws_entries: Optional[Sequence[Tuple[WorkspaceNode, str, str]]] = None) -> Tuple[Optional[WorkspaceNode], str, str]:
    cands = [p for raw in uri_or_paths if (p := uri_to_path(raw)) is not None]
    ws_entries = _ws_entries if _ws_entries is not None else _precompute_ws_entries(workspaces)
    if not ws_entries:
        return (None, "unassigned", f"External · {cands[0].name or cands[0]}") if cands else (None, "unassigned", "Unbound workspace")
    if (best := _best_prefix_ws(cands, ws_entries)) is not None:
        return best, best["id"], best.get("label") or best["id"]
    wt_mains = [mr for c in cands if (mr := _resolve_worktree_main_repo(c)) is not None]
    if (best := _best_prefix_ws(wt_mains, ws_entries)) is not None:
        return best, best["id"], best.get("label") or best["id"]
    for cand in cands:
        try:
            if cand.exists():
                continue
        except OSError:
            continue
        if (m := _ANTIGRAVITY_WORKTREE_RE.search(cand.as_posix())) and (slug := m.group(1).lower()):
            hits = [ws for ws, _, _ in ws_entries if pathlib.Path(ws["fullPath"]).name.lower() == slug]
            if len(hits) == 1:
                return hits[0], hits[0]["id"], hits[0].get("label") or hits[0]["id"]
    return (None, "unassigned", f"External · {cands[0].name or cands[0]}") if cands else (None, "unassigned", "Unbound workspace")


def _match_all_workspaces(
    uri_or_paths: Sequence[str],
    workspaces: Sequence[WorkspaceNode],
    _ws_entries: Optional[Sequence[Tuple[WorkspaceNode, str, str]]] = None,
    _uri_ws_memo: Optional[Dict[str, Optional[WorkspaceNode]]] = None,
) -> Tuple[List[WorkspaceNode], str, List[str]]:
    ws_entries = _ws_entries if _ws_entries is not None else _precompute_ws_entries(workspaces)
    matched, seen_ids, raw_labels = [], set(), []
    if not ws_entries:
        for raw in uri_or_paths:
            if (p := uri_to_path(raw)) is None:
                continue
            if p.name and p.name not in raw_labels:
                raw_labels.append(p.name)
        return matched, "", raw_labels
    for raw in uri_or_paths:
        if (p := uri_to_path(raw)) is None:
            continue
        if p.name and p.name not in raw_labels:
            raw_labels.append(p.name)
        if _uri_ws_memo is not None and raw in _uri_ws_memo:
            ws_one = _uri_ws_memo[raw]
        else:
            ws_one, _, _ = _match_workspace([raw], workspaces, _ws_entries=ws_entries)
            if _uri_ws_memo is not None:
                _uri_ws_memo[raw] = ws_one
        if ws_one is not None and ws_one["id"] not in seen_ids:
            seen_ids.add(ws_one["id"])
            matched.append(ws_one)
    pname = next((pn for ws in matched if (pn := str(ws.get("projectName") or "").strip())), "")
    folders = list(dict.fromkeys([*(fl for ws in matched for fl in (ws.get("projectFolders") or []) if fl), *(str(ws.get("label") or "").strip() for ws in matched if str(ws.get("label") or "").strip()), *raw_labels]))
    return matched, pname, folders


def _build_skill_slug_lookup(
    global_items: Sequence[GlobalItem],
    workspaces: Sequence[WorkspaceNode],
    preferred_workspaces: Sequence[WorkspaceNode] = (),
) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}

    def _reg(key: str, entry: Dict[str, Any], overwrite: bool = False) -> None:
        k1 = key.strip().lower()
        k2 = slugify_id(k1, fallback="")
        for kk in (k1, k2):
            if kk and (overwrite or kk not in out):
                out[kk] = entry

    for ws in workspaces:
        for m in ws.get("mounts", ()):
            if m.get("kind") != "skill":
                continue
            sn = str(m.get("shortName") or "").strip()
            if sn:
                _reg(sn, {"id": m["id"], "name": sn, "scope": "workspace", "scopeLabel": "Workspace Skill", "path": str(m.get("fullPath") or ""), "excerpt": str(m.get("excerpt") or ""), "fileUrl": str(m.get("fileUrl") or "")})
    for gi in global_items:
        if gi.get("kind") != "skill":
            continue
        gn = str(gi.get("title") or "").replace("Global Skill · ", "").replace("Plugin Skill · ", "").replace("全局技能 · ", "").strip()
        is_pl = bool(gi.get("pluginName")) or "/plugins/" in str(gi.get("fullPath") or "").lower()
        if gn:
            _reg(gn, {"id": gi["id"], "name": gn, "scope": "plugin" if is_pl else "global", "scopeLabel": "Plugin Skill" if is_pl else "Global Skill", "path": str(gi.get("fullPath") or ""), "excerpt": str(gi.get("excerpt") or ""), "fileUrl": str(gi.get("fileUrl") or "")}, overwrite=True)
    for pws in reversed(list(preferred_workspaces)):
        for m in pws.get("mounts", ()):
            if m.get("kind") != "skill":
                continue
            sn = str(m.get("shortName") or "").strip()
            if sn:
                _reg(sn, {"id": m["id"], "name": sn, "scope": "workspace", "scopeLabel": "Workspace Skill", "path": str(m.get("fullPath") or ""), "excerpt": str(m.get("excerpt") or ""), "fileUrl": str(m.get("fileUrl") or "")}, overwrite=True)
    return out


def _classify_skill_path(
    raw_path: str,
    skill_lookup: Dict[str, Dict[str, Any]],
    matched_ws: Optional[WorkspaceNode],
    gemini_dir: pathlib.Path,
    official_plugins_index: Optional[Dict[str, Set[str]]] = None,
    skill_slug_lookup: Optional[Mapping[str, Dict[str, Any]]] = None,
    prefix: str = "",
) -> Dict[str, Any]:
    if raw_path.startswith("builtin://") or prefix == "system":
        rem = raw_path[len("builtin://") :] if raw_path.startswith("builtin://") else raw_path
        m_b = _SKILL_PATH_RE.search(rem)
        b_name = m_b.group(1) if m_b else (pathlib.PurePosixPath(rem).parent.name or rem.strip("/") or "skill")
        return {
            "id": f"skill-builtin-{slugify_id(b_name)}",
            "name": b_name,
            "scope": "builtin",
            "scopeLabel": "Built-in Skill",
            "origin": "official",
            "originLabel": "Built-in",
            "path": "",
            "excerpt": f"Built-in system skill ({b_name})",
            "fileUrl": "",
        }
    from .origin import resolve_skill_origin
    p = pathlib.Path(raw_path)
    try:
        real_p = os.path.realpath(raw_path)
    except OSError:
        real_p = raw_path
    if matched_ws is not None:
        for m in matched_ws.get("mounts", []):
            if m.get("kind") != "skill":
                continue
            mp = m.get("fullPath") or ""
            try:
                mr = os.path.realpath(mp) if mp else ""
            except OSError:
                mr = mp
            if raw_path == mp or (mr and real_p == mr):
                orig, olbl = resolve_skill_origin(mp or raw_path, gemini_dir, official_plugins_index)
                return {"id": m["id"], "name": m["shortName"], "scope": "workspace", "scopeLabel": "Workspace Skill", "origin": orig, "originLabel": olbl, "path": mp or raw_path, "excerpt": m["excerpt"], "fileUrl": m["fileUrl"]}
    if (hit := skill_lookup.get(raw_path) or skill_lookup.get(real_p)):
        orig, olbl = resolve_skill_origin(hit.get("path") or raw_path, gemini_dir, official_plugins_index)
        return {**hit, "origin": orig, "originLabel": olbl}
    m_name = _SKILL_PATH_RE.search(raw_path)
    sk_name = m_name.group(1) if m_name else (p.parent.name or "skill")
    if skill_slug_lookup is not None:
        slug_hit = skill_slug_lookup.get(sk_name.lower()) or skill_slug_lookup.get(slugify_id(sk_name, fallback=""))
        if slug_hit is not None:
            hp = str(slug_hit.get("path") or raw_path)
            orig, olbl = resolve_skill_origin(hp, gemini_dir, official_plugins_index)
            return {**slug_hit, "origin": orig, "originLabel": olbl}
    low, gstr = raw_path.lower().replace("\\", "/"), str(gemini_dir).rstrip("/").lower().replace("\\", "/")
    if "/builtin/skills/" in low or (gstr and low.startswith(gstr) and "/builtin/" in low):
        scope, slbl = "builtin", "Built-in Skill"
    elif any(k in low for k in ("/plugins/", "marketplace", "/extensions/")) or prefix == "plugin":
        scope, slbl = "plugin", "Plugin Skill"
    elif "/.agents/skills/" in low:
        scope, slbl = ("workspace", "Workspace Skill") if (matched_ws and raw_path.startswith(matched_ws["fullPath"])) else ("global", "Global Skill")
    elif not raw_path.startswith("/"):
        scope, slbl = "global", "Global Skill"
    else:
        scope, slbl = "workspace", "External Skill"
    orig, olbl = resolve_skill_origin(raw_path, gemini_dir, official_plugins_index)
    has_file = raw_path.startswith("/") and os.path.isfile(real_p)
    rp_str = str(pathlib.Path(real_p)) if has_file else (raw_path if raw_path.startswith("/") else "")
    return {"id": f"skill-{scope}-{slugify_id(sk_name)}", "name": sk_name, "scope": scope, "scopeLabel": slbl, "origin": orig, "originLabel": olbl, "path": rp_str, "excerpt": read_excerpt(pathlib.Path(real_p), 14) if has_file else "Skill definition loaded", "fileUrl": to_file_url(pathlib.Path(real_p)) if has_file else ""}


def _scan_brain_artifacts(sdir: Optional[pathlib.Path]) -> List[ArtifactRef]:
    if sdir is None:
        return []
    try:
        entries = list(sdir.iterdir()) if sdir.is_dir() else []
    except OSError:
        return []
    prio_map = {"walkthrough.md": 0, "implementation_plan.md": 1, "task.md": 2}
    mds = []
    for f in entries:
        if not f.name.startswith(".") and f.suffix.lower() == ".md":
            try:
                if f.is_file():
                    mds.append((prio_map.get(f.name.lower(), 10), -f.stat().st_mtime, f.name, f))
            except OSError:
                continue
    return [
        {"id": f"art-{slugify_id(ap.name)}", "title": ap.name, "subtitle": f"{_ARTIFACT_LABELS.get(ap.name.lower(), f'Session Artifact ({ap.name})')} · {line_count(ap)} lines", "path": str(ap), "preview": read_excerpt(ap, 16), "fileUrl": to_file_url(ap)}
        for _, _, _, ap in sorted(mds)
    ]


def _first_md_h1(sdir: pathlib.Path) -> str:
    for fn in ("walkthrough.md", "implementation_plan.md", "task.md"):
        try:
            if not (c := sdir / fn).is_file():
                continue
            with c.open("r", encoding="utf-8", errors="replace") as fh:
                for idx, ln in enumerate(fh):
                    if idx > 25:
                        break
                    if ln.startswith("# ") and (h1 := ln[2:].strip()):
                        return h1[:64]
        except OSError:
            continue
    return ""


def _extract_tags_list(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw).strip()
    if s.startswith("["):
        try:
            if isinstance(arr := json.loads(s), list):
                return [str(x).strip() for x in arr if str(x).strip()]
        except (json.JSONDecodeError, ValueError):
            pass_noop = s
    return [tok.strip() for tok in s.split(",") if tok.strip()]


def classify_session_row(row: Mapping[str, Any]) -> Tuple[str, str]:
    title, preview, first_in = str(row.get("title") or "").strip(), str(row.get("preview") or "").strip(), str(row.get("firstUserInput") or "").strip()
    uris = [str(u) for u in (row.get("workspace_uris") or []) if u]
    if title == "Reply with exact string OK" or preview.startswith("Reply with exact string OK") or first_in.startswith("Reply with exact string OK") or any("agent-lens-doctor-" in u for u in uris):
        return "probe", ""
    for tag in _extract_tags_list(row.get("tags")):
        if (mt := _BOUNTY_TAG_RE.match(tag)):
            return "bounty_exec", mt.group(1)
    for u in uris:
        if (mc := _CONTROL_PLANE_WORKTREE_URI_RE.search(u.replace("\\", "/"))):
            return "bounty_exec", mc.group(1)
    if (mb := _BOUNTY_TITLE_BRACKET_RE.match(title)) and not (mb.group(1).isupper() and len(mb.group(1)) <= 4):
        return "bounty_exec", mb.group(1)
    if (mp := _BOUNTY_PROMPT_ID_RE.search("\n".join(x for x in (title, preview, first_in) if x))):
        return "bounty_exec", mp.group(1)
    return "human", ""


def _strip_cmd_prefix_tokens(segment: str) -> List[str]:
    s = (segment or "").strip()
    while s.startswith("(") and not s.startswith("(("):
        s = s[1:].strip()
    toks, i = s.split(), 0
    while i < len(toks) and (_ENV_ASSIGN_RE.match(toks[i]) or toks[i] in ("env", "command", "nohup", "time", "sudo")):
        i += 1
    return toks[i:]


def _is_single_segment_benign_probe(seg: str) -> bool:
    sc = seg.strip()
    if not sc:
        return False
    stages = [p.strip() for p in re.split(r"\s*\|\s*", sc) if p.strip()]
    for cand in ([sc, stages[-1]] if stages and stages[-1] != sc else [sc]):
        if not (toks := _strip_cmd_prefix_tokens(cand)):
            continue
        head = pathlib.PurePosixPath(toks[0]).name
        if head in _BENIGN_SINGLE_CMDS or (head == "command" and len(toks) >= 2 and toks[1] == "-v") or cand.startswith("command -v ") or " command -v " in cand:
            return True
        if head == "diff" and any(t == "-u" or t.startswith("-u") or t == "-ru" for t in toks[1:]):
            return True
        if head == "git" and len(toks) >= 2:
            idx = 1
            while idx < len(toks):
                if toks[idx] in _GIT_OPT_WITH_VALUE:
                    idx += 2
                elif toks[idx].startswith("-"):
                    idx += 1
                else:
                    sub, rest = toks[idx], toks[idx + 1 :]
                    if sub in ("grep", "show-ref") or (sub == "diff" and "--quiet" in rest) or (sub == "rev-parse" and "--verify" in rest):
                        return True
                    break
    return False


def _is_benign_probe_command(cmd: str) -> bool:
    raw = (cmd or "").strip()
    if not raw or raw == "background task":
        return False
    low = _WS_COLLAPSE_RE.sub(" ", raw).strip().lower()
    if "|| true" in low or "|| :" in low:
        return True
    last_stmt = ([s.strip() for s in re.split(r"\s*;\s*", low) if s.strip()] or [low])[-1]
    and_segs = [s.strip() for s in re.split(r"\s*&&\s*", last_stmt) if s.strip()]
    if not and_segs:
        return False
    if _is_single_segment_benign_probe(and_segs[-1]):
        return True
    is_filler = lambda seg: bool((t := _strip_cmd_prefix_tokens(seg.strip())) and pathlib.PurePosixPath(t[0]).name in _BENIGN_OUTPUT_FILLERS)
    return len(and_segs) > 1 and any(_is_single_segment_benign_probe(s) for s in and_segs) and all(_is_single_segment_benign_probe(s) or is_filler(s) for s in and_segs)


def _classify_command_diagnostic(cmd: str, content: str, exit_code: Optional[int], tool_name: str = "") -> str:
    low = (content or "").lower()
    if any(p in low for p in _PERMISSION_PATTERNS):
        return "permission"
    if any(p in low for p in _TIMEOUT_PATTERNS) or exit_code == 124 or (exit_code in (137, -15, -9) and any(p in low for p in _TIMEOUT_SIGNALS)):
        return "timeout"
    if exit_code == 1 and not any(p in low for p in _BENIGN_TRACEBACKS) and _is_benign_probe_command(cmd):
        return "benign"
    return "error"


def _cleaned_diag_lines(content: str, output_obj: Any = None) -> List[str]:
    chunks = []
    if isinstance(output_obj, dict) and isinstance(rs := (output_obj.get("stderr") or output_obj.get("error")), str) and rs.strip():
        chunks.append(rs)
    if content:
        chunks.append(content)
    return [ln for raw in "\n".join(chunks).splitlines() if (ln := raw.strip()) and not ln.startswith(_NOISE_LINE_PREFIXES)]


def _extract_stderr_excerpt(content: str, output_obj: Any = None, *, max_lines: int = 4, max_chars: int = 360) -> str:
    lines = _cleaned_diag_lines(content, output_obj)
    if not lines:
        return ""
    hits = [i for i, ln in enumerate(lines) if any(t in ln.lower() for t in _ERR_TOKENS)]
    chosen = lines[max(0, hits[-1] - (max_lines - 1)) : hits[-1] + 1] if hits else lines[-max_lines:]
    out = scrub_sensitive_text("\n".join(chosen[-max_lines:])).strip()
    return (out[: max_chars - 3].rstrip() + "...") if len(out) > max_chars else out


def _extract_err_summary(content: str, cmd: str = "", exit_code: Optional[int] = None, output_obj: Any = None) -> str:
    lines = _cleaned_diag_lines(content, output_obj)
    interesting = next((ln for ln in reversed(lines) if any(t in ln.lower() for t in _ERR_TOKENS)), lines[-1] if lines else "")
    if interesting:
        return interesting[:180]
    parts = [*([_WS_COLLAPSE_RE.sub(" ", cmd).strip()[:100]] if cmd else []), *([f"exit {exit_code}"] if exit_code is not None else [])]
    return " · ".join(parts) if parts else "Command execution failed"


def _extract_command_from_event_meta(ev: Mapping[str, Any]) -> str:
    def _pick_cmd(d: Mapping[str, Any]) -> str:
        return next((v for k in ("CommandLine", "command", "cmd") if (v := _as_str(d.get(k)).strip())), "")
    if (v := _pick_cmd(ev)):
        return v
    for ck in ("tool_results", "output", "metadata"):
        obj = ev.get(ck)
        items = [obj] if isinstance(obj, dict) else (obj if isinstance(obj, list) else [])
        for it in items:
            if isinstance(it, dict):
                if (v := _pick_cmd(it)) or (isinstance(it.get("args"), dict) and (v := _pick_cmd(it["args"]))):
                    return v
    return ""


HUMAN_IDLE_GAP_THRESHOLD_SEC = 1800.0


def _is_upstream_transport_error(content: str) -> bool:
    low = (content or "").lower()
    if not low or any(p in low for p in _PERMISSION_PATTERNS):
        return False
    if any(p in low for p in _TRANSPORT_NOISE):
        return True
    if any(ep in low for ep in ("streamgeneratecontent", "cloudcode-pa.googleapis.com", "oauth2.googleapis.com", "api error (attempt ")):
        if any(tok in low for tok in (": eof", "request failed:", "timeout", "deadline", "reset", "502", "503", "504", "429")):
            return True
    return False


def _is_transcript_noise_failure(content: str, tool_name: str, cmd: str = "") -> bool:
    low = (content or "").lower()
    if any(p in low for p in _PERMISSION_PATTERNS):
        return False
    if _is_upstream_transport_error(low) or any(p in low for p in _SANDBOX_NOISE):
        return True
    if tool_name in ("read_file", "view_file", "list_dir", "find_by_name", "grep_search") and any(p in low for p in _EXPLORE_PROBE_NOISE):
        return True
    return "file does not exist" in low or "path does not exist" in low


def _norm_cmd_sig(cmd: str, err_snip: str) -> str:
    base = (cmd or "").strip() or ((err_snip or "").strip().splitlines()[0] if err_snip else "")
    return _HEX_OR_NUM_RE.sub("<N>", _WS_COLLAPSE_RE.sub(" ", base).strip().lower())[:160]


def _fmt_dur(sec: float, *, spaced: bool = False) -> str:
    tot = int(round(max(0.0, sec)))
    if tot < 60:
        return f"{tot}s"
    m, r = divmod(tot, 60)
    return f"{m}m" if r == 0 else f"{m}m{' ' if spaced else ''}{r}s"


def _is_ephemeral_tmp_write(wpath: str, matched_ws: Optional[WorkspaceNode]) -> bool:
    norm = wpath.replace("\\", "/").strip()
    if not norm.startswith(("/tmp/", "/private/tmp/")):
        return False
    if matched_ws is not None:
        ws_r = matched_ws["fullPath"].rstrip("/")
        try:
            ws_real, w_real = os.path.realpath(ws_r).rstrip("/"), os.path.realpath(wpath).rstrip("/")
        except OSError:
            ws_real, w_real = ws_r, norm.rstrip("/")
        for wp_s, ws_s in ((norm.rstrip("/"), ws_r), (w_real, ws_real)):
            if ws_s and (wp_s == ws_s or wp_s.startswith(ws_s + "/")):
                return False
    return True


def _is_brain_artifact_path(wpath: str, home_dir: pathlib.Path, gemini_dir: Optional[pathlib.Path] = None) -> bool:
    if not wpath:
        return False
    variants = _lex_variants(wpath, home_dir)
    for v in variants:
        low = v.lower()
        if any(f"/.gemini/{sub}/brain/" in low for sub in APP_SUBDIRS):
            return True
    if gemini_dir is not None:
        gem_prefs = _dir_prefix_variants(gemini_dir, home_dir)
        for v in variants:
            for gp in gem_prefs:
                if any(v.startswith(f"{gp}/{sub}/brain/") for sub in APP_SUBDIRS):
                    return True
    return False


def _is_mounted_skill_doc_path(fp: str, invoked_paths: Set[str] = frozenset()) -> bool:
    if not fp:
        return False
    norm = fp.replace("\\", "/")
    low = norm.lower()
    if "/.system_generated/logs/" in low:
        return True
    if norm in invoked_paths:
        return True
    if low.endswith("/skill.md") and any(tok in low for tok in _SKILL_MOUNT_PATH_TOKENS):
        return True
    return False


def _normalize_multi_ws_modified_rel_path(
    wpath: str,
    matched_ws: Optional[WorkspaceNode],
    home_dir: pathlib.Path,
    extra_workspaces: Sequence[WorkspaceNode] = (),
) -> str:
    base_rel = _normalize_modified_rel_path(wpath, matched_ws, home_dir)
    if matched_ws is not None and not base_rel.startswith(("~", "/")):
        return base_rel
    for ews in extra_workspaces:
        if matched_ws is not None and ews.get("id") == matched_ws.get("id"):
            continue
        erel = _normalize_modified_rel_path(wpath, ews, home_dir)
        if erel and not erel.startswith(("~", "/")):
            elbl = str(ews.get("label") or ews.get("id") or "").strip()
            return f"{elbl}/{erel}" if elbl else erel
    return base_rel


def _normalize_read_rel_path(
    fp: str,
    matched_ws: Optional[WorkspaceNode],
    home_dir: pathlib.Path,
    gemini_dir: Optional[pathlib.Path] = None,
    extra_workspaces: Sequence[WorkspaceNode] = (),
) -> Tuple[str, bool]:
    if _is_brain_artifact_path(fp, home_dir, gemini_dir):
        base = pathlib.PurePosixPath(fp.replace("\\", "/")).name or pathlib.Path(fp).name
        return base, True
    return _normalize_multi_ws_modified_rel_path(fp, matched_ws, home_dir, extra_workspaces), False


def _aggregate_files_read(
    all_fr: Sequence[Mapping[str, Any]],
    matched_ws: Optional[WorkspaceNode],
    home_dir: pathlib.Path,
    gemini_dir: Optional[pathlib.Path] = None,
    invoked_paths: Set[str] = frozenset(),
    extra_workspaces: Sequence[WorkspaceNode] = (),
) -> List[Dict[str, Any]]:
    by_key: Dict[str, Dict[str, Any]] = {}
    for fr in all_fr:
        fp = str(fr.get("path") or "").strip()
        if not fp or _is_mounted_skill_doc_path(fp, invoked_paths):
            continue
        rel, is_art = _normalize_read_rel_path(fp, matched_ws, home_dir, gemini_dir, extra_workspaces=extra_workspaces)
        key = f"art:{rel}" if is_art else (rel or fp)
        t_idx = int(fr.get("turn") or 0)
        if key not in by_key:
            by_key[key] = {
                "relPath": rel or fp,
                "fullPath": fp,
                "readCount": 1,
                "turnIndices": [t_idx] if t_idx > 0 else [],
                "isArtifact": is_art,
            }
        else:
            rec = by_key[key]
            rec["readCount"] = int(rec["readCount"]) + 1
            if t_idx > 0 and t_idx not in rec["turnIndices"]:
                rec["turnIndices"].append(t_idx)
    repo_reads = [r for r in by_key.values() if not r["isArtifact"]]
    art_reads = [r for r in by_key.values() if r["isArtifact"]]
    repo_reads.sort(key=lambda r: (-int(r["readCount"]), str(r["relPath"])))
    art_reads.sort(key=lambda r: (-int(r["readCount"]), str(r["relPath"])))
    return [*repo_reads, *art_reads]


def _normalize_modified_rel_path(wpath: str, matched_ws: Optional[WorkspaceNode], home_dir: pathlib.Path) -> str:
    ws_r = matched_ws["fullPath"].rstrip("/") if matched_ws is not None else ""
    w_r = wpath.rstrip("/")
    if ws_r and w_r.startswith(ws_r + "/"):
        return w_r[len(ws_r) + 1 :]
    try:
        ws_real, w_real = (os.path.realpath(ws_r).rstrip("/") if ws_r else ""), os.path.realpath(w_r).rstrip("/")
    except OSError:
        ws_real, w_real = ws_r, w_r
    if ws_real and w_real.startswith(ws_real + "/"):
        return w_real[len(ws_real) + 1 :]
    try:
        cur = pathlib.Path(wpath).expanduser()
        cur = cur if cur.is_dir() else cur.parent
        for _ in range(10):
            if (ge := cur / ".git").is_file():
                mr = _resolve_worktree_main_repo(cur, max_ascend=0)
                ok = matched_ws is None or (mr is not None and (str(mr).rstrip("/") == ws_r or (ws_real and os.path.realpath(str(mr)).rstrip("/") == ws_real)))
                if ok:
                    wt_r, wt_real = str(cur).rstrip("/"), os.path.realpath(str(cur)).rstrip("/")
                    for wp_s, wt_s in ((w_r, wt_r), (w_real, wt_real)):
                        if wt_s and wp_s.startswith(wt_s + "/"):
                            return wp_s[len(wt_s) + 1 :]
                break
            if ge.is_dir() or cur.parent == cur:
                break
            cur = cur.parent
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    np = w_r.replace("\\", "/")
    if (ma := _ANTIGRAVITY_WORKTREE_REL_RE.search(np)) and (matched_ws is None or pathlib.Path(ws_r).name.lower() == ma.group(1).lower()):
        return ma.group(3)
    if (mc := _CONTROL_PLANE_WORKTREE_REL_RE.search(np)):
        return mc.group(2)
    return display_path(pathlib.Path(wpath), home_dir)


def _find_duplicate_skill_slugs(matched_ws: Optional[WorkspaceNode], global_items: Sequence[GlobalItem]) -> List[str]:
    if matched_ws is None or not global_items:
        return []
    gnames = {str(gi.get("title") or "").replace("Global Skill · ", "").replace("全局技能 · ", "").strip() for gi in global_items if gi.get("kind") == "skill"} - {""}
    return list(dict.fromkeys(sn for m in matched_ws.get("mounts", []) if m.get("kind") == "skill" and (sn := str(m.get("shortName") or "").strip()) in gnames))


def _find_workspace_scoped_findings(matched_ws: Optional[WorkspaceNode], audit_findings: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if matched_ws is None or not audit_findings or not (ws_r := matched_ws["fullPath"].rstrip("/")):
        return []
    try:
        ws_real = os.path.realpath(ws_r).rstrip("/")
    except OSError:
        ws_real = ws_r
    out = []
    for f in audit_findings:
        if not (fp := str(f.get("path") or "").rstrip("/")):
            continue
        try:
            fr = os.path.realpath(fp).rstrip("/")
        except OSError:
            fr = fp
        if fp == ws_r or fp.startswith(ws_r + "/") or (ws_real and (fr == ws_real or fr.startswith(ws_real + "/"))):
            out.append(f)
            if len(out) >= 3:
                break
    return out


def _distill_session_signals(
    parsed: Mapping[str, Any], matched_ws: Optional[WorkspaceNode], home_dir: pathlib.Path, *,
    extra_repo_writes: Sequence[Tuple[str, int]] = (), extra_cmd_events: Sequence[Mapping[str, Any]] = (),
    global_items: Sequence[GlobalItem] = (), audit_findings: Sequence[Dict[str, Any]] = (),
    extra_workspaces: Sequence[WorkspaceNode] = (),
) -> Dict[str, Any]:
    raw_turns = parsed.get("rawTurns") or []
    all_writes = list(parsed.get("repoWrites") or []) + list(extra_repo_writes)
    all_cmds = list(parsed.get("cmdEvents") or []) + list(extra_cmd_events)

    files_by_key: Dict[str, ModifiedFileItem] = {}
    per_turn_files: Dict[int, List[str]] = {}
    for wpath, t_idx in all_writes:
        if not wpath or _is_ephemeral_tmp_write(wpath, matched_ws):
            continue
        rel = _normalize_multi_ws_modified_rel_path(wpath, matched_ws, home_dir, extra_workspaces)
        key = rel or wpath
        if key not in files_by_key:
            files_by_key[key] = {"relPath": rel, "fullPath": wpath, "editCount": 1, "turnIndices": [t_idx] if t_idx > 0 else []}
        else:
            files_by_key[key]["editCount"] += 1
            if t_idx > 0 and t_idx not in files_by_key[key]["turnIndices"]:
                files_by_key[key]["turnIndices"].append(t_idx)
        if t_idx > 0 and rel not in (tl := per_turn_files.setdefault(t_idx, [])):
            tl.append(rel)
    files_modified = list(files_by_key.values())

    anomalies: List[SessionAnomaly] = []
    turn_durs: Dict[int, float] = {}
    lat_spikes = 0
    for idx_t, rt in enumerate(raw_turns, start=1):
        s_ts, e_ts = rt.get("startTs"), rt.get("endTs")
        wall_dur = round(max(0.0, float(e_ts) - float(s_ts)), 1) if (s_ts is not None and e_ts is not None) else 0.0
        dur = round(max(0.0, float(rt["activeDurationSec"])), 1) if "activeDurationSec" in rt else wall_dur
        turn_durs[idx_t] = dur
        mg = float(rt["maxActiveStepGapSec"]) if "maxActiveStepGapSec" in rt else float(rt.get("maxStepGapSec") or 0.0)
        if dur >= 180.0 or mg >= 90.0:
            lat_spikes += 1
            anomalies.append({
                "id": f"anom-latency-{idx_t}", "severity": "warn", "category": "timeout", "kind": "latency_spike",
                "title": f"Turn {idx_t} slow ({_fmt_dur(dur, spaced=True)})",
                "detail": f"Turn took {_fmt_dur(dur, spaced=True)}" + (f", max step gap {_fmt_dur(mg, spaced=True)}" if mg >= 90.0 else "") + ". Check for long waits or blocking commands.",
                "turnIndex": idx_t, "stepIndex": rt.get("startStep") if isinstance(rt.get("startStep"), int) else None,
            })

    last_ok_by_sig: Dict[str, int] = {}
    last_suite_ok = -1
    for i, ev in enumerate(all_cmds):
        if str(ev.get("kind") or "") == "command_ok":
            if (sig := str(ev.get("sig") or "").strip()):
                last_ok_by_sig[sig] = i
            if any(kw in str(ev.get("cmd") or sig).lower() for kw in _GATE_TEST_PASS_KWS):
                last_suite_ok = i

    ev_cats, ev_srec, has_unres_after = [], [], False
    for i, ev in enumerate(all_cmds):
        kind, sig = str(ev.get("kind") or ""), str(ev.get("sig") or "").strip()
        if kind not in ("command_fail", "error"):
            ev_cats.append("none")
            ev_srec.append(False)
            continue
        rc = str(ev.get("category") or "").strip().lower()
        if rc not in ("error", "timeout", "permission", "benign"):
            rc = _classify_command_diagnostic(str(ev.get("cmd") or ""), str(ev.get("stderrExcerpt") or ev.get("summary") or ""), ev.get("exitCode") if isinstance(ev.get("exitCode"), int) else None, str(ev.get("tool") or ""))
        sr = bool(sig and last_ok_by_sig.get(sig, -1) > i)
        ev_cats.append(rc)
        ev_srec.append(sr)
        if rc != "benign" and not sr and last_suite_ok >= 0 and i > last_suite_ok:
            has_unres_after = True

    suite_clears = last_suite_ok >= 0 and not has_unres_after
    sig_stats: Dict[str, Dict[str, Any]] = {}
    eff_cat_by_step_sig: Dict[Tuple[int, str], str] = {}
    benign_cnt = 0
    turn_unres_err: Dict[int, int] = {}

    for i, ev in enumerate(all_cmds):
        sig, kind = str(ev.get("sig") or "").strip(), str(ev.get("kind") or "")
        if not sig:
            continue
        st = sig_stats.setdefault(sig, {"failCount": 0, "nonBenignFailCount": 0, "lastKind": kind, "lastFail": None, "lastFailCategory": "none", "recovered": False})
        st["lastKind"] = kind
        if kind in ("command_fail", "error"):
            rc, sr = ev_cats[i], ev_srec[i]
            suite_rec = bool(suite_clears and rc == "error" and i < last_suite_ok)
            eff = "benign" if (rc == "benign" or sr or suite_rec) else rc
            step_n = ev.get("step") if isinstance(ev.get("step"), int) else -1
            if _DIAG_PRIORITY.get(eff, 0) >= _DIAG_PRIORITY.get(eff_cat_by_step_sig.get((step_n, sig), "none"), 0):
                eff_cat_by_step_sig[(step_n, sig)] = eff
            st["failCount"] += 1
            if rc != "benign":
                st["nonBenignFailCount"] += 1
            if eff == "benign":
                benign_cnt += 1
                if sr or suite_rec:
                    st["recovered"], st["lastFail"], st["lastFailCategory"] = True, ev, "benign"
            else:
                st["lastFail"], st["lastFailCategory"] = ev, eff
                if eff == "error":
                    ft = int(ev.get("turn") or 1)
                    turn_unres_err[ft] = turn_unres_err.get(ft, 0) + 1

    unres_by_ct: Dict[Tuple[str, int], Dict[str, Any]] = {}
    thrash_by_t: Dict[int, Dict[str, Any]] = {}
    unres_counts = {"error": 0, "timeout": 0, "permission": 0}
    for st in sig_stats.values():
        if st["nonBenignFailCount"] <= 0 or st["lastFail"] is None:
            continue
        lf = st["lastFail"]
        ft, fs, fsum, ec = int(lf.get("turn") or 1), (lf.get("step") if isinstance(lf.get("step"), int) else None), str(lf.get("summary") or "Command execution failed"), str(st["lastFailCategory"] or "error")
        if ec in unres_counts and st["lastKind"] != "command_ok" and not st["recovered"]:
            unres_counts[ec] += 1
            b = unres_by_ct.setdefault((ec, ft), {"count": 0, "summary": fsum, "step": fs})
            b["count"], b["summary"], b["step"] = b["count"] + 1, fsum, fs
        elif st["nonBenignFailCount"] >= 2 and (st["lastKind"] == "command_ok" or st["recovered"]):
            b = thrash_by_t.setdefault(ft, {"count": 0, "totalFails": 0, "summary": fsum, "step": fs})
            b["count"], b["totalFails"], b["summary"], b["step"] = b["count"] + 1, b["totalFails"] + st["nonBenignFailCount"], fsum, fs

    unres_turns = set()
    cat_meta = {
        "permission": ("anom-perm-turn", "warn", "permission_blocked", "blocked by rule or permission", "had {n} permission blocks"),
        "timeout": ("anom-timeout-turn", "warn", "timeout_error", "timed out", "had {n} timeouts"),
        "error": ("anom-unresolved-turn", "danger", "unresolved_error", "has unresolved error", "has {n} unresolved errors"),
    }
    for (ec, ft), b in unres_by_ct.items():
        unres_turns.add(ft)
        aid, sev, kind, s1, sm = cat_meta[ec]
        anomalies.append({"id": f"{aid}-{ft}", "severity": sev, "category": ec, "kind": kind, "title": f"Turn {ft} {s1 if b['count'] == 1 else sm.format(n=b['count'])}", "detail": str(b["summary"]), "turnIndex": ft, "stepIndex": b["step"]})

    for ft, b in thrash_by_t.items():
        title = f"Turn {ft} retried command ({b['totalFails']} failures before recovery)" if b["count"] == 1 else f"Turn {ft} retried {b['count']} commands ({b['totalFails']} failures)"
        anomalies.append({"id": f"anom-thrash-turn-{ft}", "severity": "warn", "category": "benign", "kind": "retry_thrash", "title": title, "detail": str(b["summary"]), "turnIndex": ft, "stepIndex": b["step"]})
    for idx_t, rt in enumerate(raw_turns, start=1):
        if (ec := turn_unres_err.get(idx_t, 0)) >= 3 and idx_t not in thrash_by_t and idx_t not in unres_turns:
            anomalies.append({"id": f"anom-thrash-turn-{idx_t}", "severity": "warn", "category": "benign", "kind": "retry_thrash", "title": f"Turn {idx_t} repeated command failures ({ec} errors)", "detail": str((rt.get("errorSummaries") or ["Multiple command failures within a single turn"])[-1]), "turnIndex": idx_t, "stepIndex": rt.get("startStep") if isinstance(rt.get("startStep"), int) else None})

    dup_slugs = _find_duplicate_skill_slugs(matched_ws, global_items)
    for slug in dup_slugs:
        anomalies.append({"id": f"anom-dup-skill-{slugify_id(slug)}", "severity": "warn", "category": "benign", "kind": "duplicate_skill_mount", "title": f"Duplicate skill mount: {slug}", "detail": "Mounted in both global and workspace scopes; keep only one.", "turnIndex": None, "stepIndex": None, "targetSkillSlug": slug})
    for finding in _find_workspace_scoped_findings(matched_ws, audit_findings):
        anomalies.append({"id": f"anom-ws-cfg-{finding['id']}", "severity": "warn", "category": "benign", "kind": "workspace_misconfig", "title": str(finding.get("title") or "Workspace config warning"), "detail": str(finding.get("detail") or ""), "turnIndex": None, "stepIndex": None, "targetFindingId": str(finding.get("id") or "")})

    turn_sev: Dict[int, str] = {}
    for a in anomalies:
        if isinstance(ti := a.get("turnIndex"), int):
            if a.get("severity") == "danger" or turn_sev.get(ti, "none") != "danger":
                turn_sev[ti] = str(a.get("severity") or "warn")

    issue_counts = {"error": unres_counts["error"], "timeout": unres_counts["timeout"] + lat_spikes, "permission": unres_counts["permission"], "benign": benign_cnt}
    unres_cat = next((k for k in ("error", "timeout", "permission") if unres_counts[k] > 0), "none")
    issue_cat = next((k for k in ("error", "timeout", "permission", "benign") if issue_counts[k] > 0), "none")
    return {
        "filesModified": files_modified, "perTurnFiles": per_turn_files, "turnDurations": turn_durs, "turnSeverity": turn_sev,
        "anomalies": anomalies, "duplicateSkillSlugs": set(dup_slugs), "durationSec": round(sum(turn_durs.values()), 1),
        "modifiedFileCount": len(files_modified), "anomalyCount": len(anomalies),
        "anomalySeverity": "danger" if any(a.get("severity") == "danger" for a in anomalies) else ("warn" if anomalies else "none"),
        "issueCategory": issue_cat, "issueCounts": issue_counts, "unresolvedCategory": unres_cat,
        "effectiveCatByStepSig": eff_cat_by_step_sig, "turnUnresolvedErrorCounts": turn_unres_err,
    }


def _diff_line_counts(old_s: str, new_s: str) -> Tuple[int, int]:
    if not old_s and not new_s:
        return 0, 0
    ol, nl = old_s.splitlines(), new_s.splitlines()
    if len(old_s) + len(new_s) > 40000:
        return len(nl), len(ol)
    import difflib
    adds = dels = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ol, nl).get_opcodes():
        if tag in ("insert", "replace"):
            adds += j2 - j1
        if tag in ("delete", "replace"):
            dels += i2 - i1
    return adds, dels


def _compute_tool_line_delta(tname: str, targs: Mapping[str, Any], wpath: str = "") -> Tuple[int, int]:
    ins = dels = 0
    if tname == "edit_file":
        ins, dels = _diff_line_counts(_as_str(targs.get("Target")), _as_str(targs.get("Replacement")))
    elif tname == "replace_file_content":
        ins, dels = _diff_line_counts(_as_str(targs.get("TargetContent")), _as_str(targs.get("ReplacementContent")))
    elif tname == "multi_replace_file_content" and isinstance(chunks := unquote_arg(targs.get("ReplacementChunks")), list):
        for ch in chunks:
            if isinstance(ch, dict):
                ca, cd = _diff_line_counts(_as_str(ch.get("TargetContent")), _as_str(ch.get("ReplacementContent")))
                ins, dels = ins + ca, dels + cd
    elif tname in ("write_file", "write_to_file") and (cs := _as_str(targs.get("Content") or targs.get("CodeContent"))):
        ins = len(cs.splitlines())
    if ins == 0 and dels == 0:
        if tname in ("write_file", "write_to_file"):
            lc = line_count(pathlib.Path(wpath)) if wpath else 0
            return (max(1, min(120, lc)) if lc > 0 else 12), 0
        return 6, 2
    return ins, dels


def _extract_mcp_server_from_tool(tname: str) -> Optional[str]:
    for pre, sep in (("mcp__", "__"), ("mcp_", "_")):
        if tname.startswith(pre) and (p0 := tname[len(pre) :].split(sep)[0].strip()):
            return p0.lower()
    return None


def _build_lane_segments(samples: Sequence[Mapping[str, Any]], t_min: Optional[float], t_max: Optional[float], is_running: bool) -> List[int]:
    segs = [0] * 32
    if not samples:
        if is_running:
            segs[31] = 3
        return segs
    mapped, last_seg = False, -1
    if t_min is not None and t_max is not None and t_max > t_min:
        span = t_max - t_min
        for smp in samples:
            if (tv := smp.get("ts")) is None:
                continue
            seg = min(31, max(0, int((float(tv) - t_min) / span * 31.999)))
            segs[seg] = max(segs[seg], 2 if smp.get("fail") else 1)
            mapped, last_seg = True, max(last_seg, seg)
    if not mapped:
        for idx, smp in enumerate(samples):
            seg = min(31, round(idx * 31 / max(1, len(samples) - 1)))
            segs[seg] = max(segs[seg], 2 if smp.get("fail") else 1)
            last_seg = max(last_seg, seg)
    if is_running:
        segs[last_seg if last_seg >= 0 else 31] = 3
    return segs


def _lane_role_en(role: str) -> str:
    return {"编队主控": "Coordinator", "任务主控": "Lead", "会话主控": "Main", "独立审验": "Verifier", "阻塞巡检": "Monitor", "Swarm 成员": "Worker", "Swarm Worker": "Worker", "子智能体": "Subagent", "并行子智能体": "Subagent", "Parallel Subagent": "Subagent"}.get(role, role or "Worker")


def _build_cardiogram(parsed: Mapping[str, Any], distilled: Mapping[str, Any], final_summary: Mapping[str, Any], roster: Sequence[RosterMember], children: Sequence[Mapping[str, Any]], child_parsed_map: Mapping[str, Mapping[str, Any]]) -> CardiogramData:
    samples = list(parsed.get("stepSamples") or [])
    s_len, is_running = len(samples), final_summary.get("status") == "running"
    eff_cat_map = distilled.get("effectiveCatByStepSig") or {}

    def _fail_cat(fo: Mapping[str, Any], step_n: int) -> str:
        if (m := eff_cat_map.get((step_n, str(fo.get("sig") or "")))) in ("error", "timeout", "permission", "benign"):
            return m
        if (rc := str(fo.get("category") or "").strip().lower()) in ("error", "timeout", "permission", "benign"):
            return rc
        return _classify_command_diagnostic(str(fo.get("cmd") or ""), str(fo.get("stderrExcerpt") or fo.get("summary") or ""), fo.get("exitCode") if isinstance(fo.get("exitCode"), int) else None, str(fo.get("tool") or ""))

    bars: List[int] = []
    orange_set: Set[int] = set()
    raw_spikes: List[Tuple[int, int, CardiogramSpike]] = []
    slices: List[CardiogramSlice] = []

    if s_len == 0:
        bars = [14] * 64
        slices = [{"binIndex": b, "turnIndex": 1, "stepIndex": 0, "stepRange": "", "category": "none", "summary": "No step telemetry recorded", "cmd": "", "cmdRecorded": False, "exitCode": None, "stderrExcerpt": "", "toolNames": [], "durationSec": 0.0} for b in range(64)]
    else:
        for b in range(64):
            covered = samples[(b * s_len) // 64 : min(s_len, max((b * s_len) // 64 + 1, ((b + 1) * s_len) // 64))] if s_len >= 64 else [samples[min(s_len - 1, (b * s_len) // 64)]]
            bars.append(max(max(14, min(98, int(18 + min(32, int(s.get("tools") or 0) * 10) + min(20, int(s.get("outTok") or 0) // 250) + min(24, int(float(s.get("gapSec") or 0.0) // 3))))) for s in covered))
            best_cat, best_fail, best_fstep, max_gap, bin_tools, last_cmd = "none", None, int(covered[0].get("step") or 0), 0.0, [], ""
            min_s = max_s = best_fstep
            p_turn, p_step = int(covered[0].get("turn") or 1), best_fstep
            for smp in covered:
                sn = int(smp.get("step") or 0)
                min_s, max_s, max_gap = min(min_s, sn), max(max_s, sn), max(max_gap, float(smp.get("gapSec") or 0.0))
                for tn in smp.get("toolNames") or ():
                    if tn and str(tn) not in bin_tools and len(bin_tools) < 6:
                        bin_tools.append(str(tn))
                if (lc := str(smp.get("lastCmd") or "").strip()):
                    last_cmd = lc
                if isinstance(fo := smp.get("fail"), dict):
                    fc = _fail_cat(fo, sn)
                    if _DIAG_PRIORITY.get(fc, 0) > _DIAG_PRIORITY.get(best_cat, 0):
                        best_cat, best_fail, best_fstep, p_turn, p_step = fc, fo, sn, int(smp.get("turn") or p_turn), sn
                elif float(smp.get("gapSec") or 0.0) >= 60.0 and _DIAG_PRIORITY["timeout"] > _DIAG_PRIORITY.get(best_cat, 0):
                    best_cat, p_turn, p_step = "timeout", int(smp.get("turn") or p_turn), sn
            step_range = f"Step {min_s}" if min_s == max_s else f"Steps {min_s}-{max_s}"
            if best_fail is not None:
                rcmd, rtool = str(best_fail.get("cmd") or "").strip(), str(best_fail.get("tool") or "").strip()
                frec = bool(best_fail.get("cmdRecorded", bool((rcmd and rcmd != "background task") or (rtool and rtool != "run_command"))))
                sl_cmd, sl_exit, sl_err, sl_sum, p_step = scrub_sensitive_text(rcmd or rtool or "background task")[:120], (best_fail.get("exitCode") if isinstance(best_fail.get("exitCode"), int) else None), str(best_fail.get("stderrExcerpt") or ""), (str(best_fail.get("summary") or "").strip()[:200] or "Command execution failed"), best_fstep
            else:
                frec, sl_cmd, sl_exit, sl_err = bool(last_cmd), (scrub_sensitive_text(last_cmd)[:120] if last_cmd else ""), None, ""
                sl_sum = f"Turn {p_turn} slow step ({_fmt_dur(max_gap)})" if best_cat == "timeout" else (f"Ran {sl_cmd[:80]}" if sl_cmd else (f"Used {', '.join(bin_tools[:3])}" if bin_tools else f"Turn {p_turn} · {step_range}"))
            slices.append({"binIndex": b, "turnIndex": p_turn, "stepIndex": p_step, "stepRange": step_range, "category": best_cat, "summary": sl_sum, "cmd": sl_cmd, "cmdRecorded": frec, "exitCode": sl_exit, "stderrExcerpt": sl_err, "toolNames": bin_tools, "durationSec": round(max_gap, 1)})

        sig_counts = Counter(str(smp["fail"].get("sig") or "") for smp in samples if isinstance(smp.get("fail"), dict) and _fail_cat(smp["fail"], int(smp.get("step") or 0)) != "benign" and smp["fail"].get("sig"))
        turns_with_spike: Set[int] = set()
        for s_idx, smp in enumerate(samples):
            b_ex, t_idx, step_n = min(63, round(s_idx * 63 / max(1, s_len - 1))), int(smp.get("turn") or 1), int(smp.get("step") or s_idx)
            if isinstance(fo := smp.get("fail"), dict):
                ec = _fail_cat(fo, step_n)
                if ec == "benign":
                    continue
                turns_with_spike.add(t_idx)
                ex_c = fo.get("exitCode") if isinstance(fo.get("exitCode"), int) else None
                scnt = int(sig_counts.get(str(fo.get("sig") or ""), 1))
                sev_rank = (3 if ex_c is not None else 2) + (1 if ec == "error" else 0)
                lbl = f"Retry ×{scnt}" if scnt >= 2 else (f"Exit {ex_c}" if ex_c is not None else "Tool Error")
                rcmd_full = str(fo.get("fullCmd") or fo.get("cmd") or "").strip()
                rcmd_trunc = bool(fo.get("cmdTruncated"))
                rcmd, rtool = str(fo.get("cmd") or "").strip(), str(fo.get("tool") or "").strip()
                cmd_rec = bool(fo.get("cmdRecorded", bool((rcmd and rcmd != "background task") or (rtool and rtool != "run_command"))))
                rsum = str(fo.get("summary") or "").strip()
                spike_risk = _lazy_analyze_command_risk(rcmd_full, truncated=rcmd_trunc) if (rcmd_full and rcmd_full != "background task") else None
                orange_set.add(b_ex)
                bars[b_ex] = max(bars[b_ex], 86 if ex_c is not None else 78)
                raw_spikes.append((b_ex, sev_rank, {"binIndex": b_ex, "barIndices": [b_ex], "label": lbl, "cmd": scrub_sensitive_text(rcmd or rtool or "background task")[:120], "cmdRecorded": cmd_rec, "exitCode": ex_c, "summary": "Command execution failed" if (not rsum or rsum == "命令执行异常") else rsum[:200], "stderrExcerpt": str(fo.get("stderrExcerpt") or ""), "category": ec, "turnIndex": t_idx, "stepIndex": step_n, **({"commandRisk": spike_risk} if spike_risk else {})}))
            elif (gs := float(smp.get("gapSec") or 0.0)) >= 60.0:
                turns_with_spike.add(t_idx)
                orange_set.add(b_ex)
                bars[b_ex] = max(bars[b_ex], 78)
                raw_spikes.append((b_ex, 1, {"binIndex": b_ex, "barIndices": [b_ex], "label": f"Slow {int(gs // 60)}m" if gs >= 120.0 else f"Slow {int(round(gs))}s", "cmd": "step-latency", "cmdRecorded": False, "exitCode": None, "summary": f"Turn {t_idx} step latency {_fmt_dur(gs)}", "stderrExcerpt": "", "category": "timeout", "turnIndex": t_idx, "stepIndex": step_n}))

        for t_idx, dur in sorted((distilled.get("turnDurations") or {}).items()):
            if float(dur) >= 180.0 and int(t_idx) not in turns_with_spike:
                if (lp := next((i for i in range(s_len - 1, -1, -1) if int(samples[i].get("turn") or 1) == int(t_idx)), -1)) >= 0:
                    b_ex = min(63, round(lp * 63 / max(1, s_len - 1)))
                    orange_set.add(b_ex)
                    bars[b_ex] = max(bars[b_ex], 78)
                    if _DIAG_PRIORITY["timeout"] > _DIAG_PRIORITY.get(slices[b_ex]["category"], 0):
                        slices[b_ex].update({"category": "timeout", "summary": f"Turn {t_idx} duration {_fmt_dur(float(dur))}", "durationSec": round(float(dur), 1)})
                    raw_spikes.append((b_ex, 1, {"binIndex": b_ex, "barIndices": [b_ex], "label": f"Slow {int(float(dur) // 60)}m", "cmd": "turn-latency", "cmdRecorded": False, "exitCode": None, "summary": f"Turn {t_idx} duration {_fmt_dur(float(dur))}", "stderrExcerpt": "", "category": "timeout", "turnIndex": int(t_idx), "stepIndex": int(samples[lp].get("step") or lp)}))

    clusters: List[Dict[str, Any]] = []
    for b_idx, sev_rank, sp in sorted(raw_spikes, key=lambda it: (it[0], -it[1])):
        if clusters and (b_idx - clusters[-1]["anchor"]) < 5:
            cl = clusters[-1]
            if b_idx not in cl["barIndices"]:
                cl["barIndices"].append(b_idx)
            if sev_rank > cl["sevRank"]:
                cl["sevRank"], cl["best"] = sev_rank, sp
        else:
            clusters.append({"anchor": b_idx, "sevRank": sev_rank, "barIndices": [b_idx], "best": sp})

    chosen: List[CardiogramSpike] = []
    for cl in sorted(clusters, key=lambda c: (-c["sevRank"], -len(c["barIndices"]), int(c["best"]["binIndex"]))):
        if any(abs(int(cl["best"]["binIndex"]) - int(ex["binIndex"])) < 5 for ex in chosen):
            continue
        chosen.append({**cl["best"], "barIndices": sorted(set(int(x) for x in cl["barIndices"]))})
        if len(chosen) >= 4:
            break
    chosen.sort(key=lambda sp: int(sp["binIndex"]))

    root_h, root_r = (roster[0]["handle"], _lane_role_en(roster[0]["role"])) if roster else ("@agent-main", "Main")
    tracks: List[Tuple[str, str, Sequence[Mapping[str, Any]], bool]] = [(root_h, root_r, samples, is_running)]
    used_h = {root_h}
    rbc = {r["conversationId"]: r for r in roster[1:] if r.get("conversationId")}
    for ch in children:
        if len(tracks) >= 4:
            break
        cid = str(ch.get("conversation_id") or "")
        h = f"@{str(ch.get('agent_name') or cid[:8])}"
        if h not in used_h:
            used_h.add(h)
            tracks.append((h, _lane_role_en(rbc[cid]["role"]) if cid in rbc else "Worker", list((child_parsed_map.get(cid) or {}).get("stepSamples") or []), recorded_status(ch) == "running"))
    for rm in roster[1:]:
        if len(tracks) >= 4:
            break
        if rm["handle"] not in used_h:
            used_h.add(rm["handle"])
            tracks.append((rm["handle"], _lane_role_en(rm["role"]), [], rm["status"] in ("Running", "运行中")))

    all_ts = [float(smp["ts"]) for _, _, ts_list, _ in tracks for smp in ts_list if smp.get("ts") is not None]
    tmin, tmax = (min(all_ts), max(all_ts)) if all_ts else (None, None)
    return {
        "bars": bars, "orangeBins": sorted(orange_set), "spikes": chosen, "slices": slices,
        "swimlanes": [{"trackLabel": f"LANE {i:02d}", "handle": h, "role": r, "segments": _build_lane_segments(tsl, tmin, tmax, lr)} for i, (h, r, tsl, lr) in enumerate(tracks, start=1)],
        "overflowTracks": max(0, max(len(roster), len(tracks)) - 4), "liveTailStart": 61 if is_running else None,
        "sampleCount": s_len if s_len > 0 else int(final_summary.get("stepCount") or 0),
    }


def _build_oscilloscope(
    parsed: Mapping[str, Any],
    distilled: Mapping[str, Any],
    final_summary: Mapping[str, Any],
    roster: Sequence[RosterMember],
    children: Sequence[Mapping[str, Any]],
    child_parsed_map: Mapping[str, Mapping[str, Any]],
    awakened: Sequence[AwakenedItem],
    matched_ws: Optional[WorkspaceNode],
    home_dir: pathlib.Path,
    valid_wake_slugs: Optional[Set[str]] = None,
    *,
    extra_workspaces: Sequence[WorkspaceNode] = (),
    extra_step_wakes: Optional[Mapping[int, Sequence[str]]] = None,
    turn_skills_map: Optional[Mapping[int, Sequence[str]]] = None,
    skill_display_map: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    root_samples = list(parsed.get("stepSamples") or [])
    is_running = final_summary.get("status") == "running"
    eff_cat_map = distilled.get("effectiveCatByStepSig") or {}

    def _cat_for(fo: Mapping[str, Any], step_n: int, is_root: bool) -> str:
        if is_root and (m := eff_cat_map.get((step_n, str(fo.get("sig") or "")))) in ("error", "timeout", "permission", "benign"):
            return m
        if (rc := str(fo.get("category") or "").strip().lower()) in ("error", "timeout", "permission", "benign"):
            return rc
        return _classify_command_diagnostic(
            str(fo.get("cmd") or ""),
            str(fo.get("stderrExcerpt") or fo.get("summary") or ""),
            fo.get("exitCode") if isinstance(fo.get("exitCode"), int) else None,
            str(fo.get("tool") or ""),
        )

    root_h, root_r = (roster[0]["handle"], _lane_role_en(roster[0]["role"])) if roster else ("@agent-main", "Main")
    root_st = roster[0]["status"] if roster else ("Running" if is_running else "Idle")
    raw_tracks: List[Tuple[str, str, str, List[Mapping[str, Any]], bool, int]] = [
        (root_h, root_r, root_st, root_samples, is_running, len(root_samples) or int(final_summary.get("stepCount") or 0))
    ]
    used_h = {root_h}
    rbc = {r["conversationId"]: r for r in roster[1:] if r.get("conversationId")}
    for ch in children:
        cid = str(ch.get("conversation_id") or "")
        h = f"@{str(ch.get('agent_name') or cid[:8])}"
        if h in used_h:
            continue
        used_h.add(h)
        ch_samples = list((child_parsed_map.get(cid) or {}).get("stepSamples") or [])
        ch_run = recorded_status(ch) == "running"
        rm_ref = rbc.get(cid)
        raw_tracks.append((
            h,
            _lane_role_en(rm_ref["role"]) if rm_ref else "Worker",
            rm_ref["status"] if rm_ref else ("Running" if ch_run else "Idle"),
            ch_samples,
            ch_run,
            len(ch_samples) or int(ch.get("step_count") or 0),
        ))
    for rm in roster[1:]:
        if rm["handle"] in used_h:
            continue
        used_h.add(rm["handle"])
        rm_run = rm["status"] in ("Running", "Working", "运行中")
        raw_tracks.append((rm["handle"], _lane_role_en(rm["role"]), rm["status"], [], rm_run, int(rm.get("stepCount") or 0)))

    all_ts = sorted(set(float(smp["ts"]) for _, _, _, tsl, _, _ in raw_tracks for smp in tsl if smp.get("ts") is not None))
    tmin, tmax = (all_ts[0], all_ts[-1]) if all_ts else (None, None)
    raw_ivs: List[Tuple[float, float]] = []
    for rt_iv in parsed.get("rawTurns") or ():
        st_v, et_v = rt_iv.get("startTs"), rt_iv.get("endTs")
        if st_v is not None and et_v is not None and float(et_v) >= float(st_v):
            raw_ivs.append((float(st_v), float(et_v)))
    for _, _, _, c_tsl, _, _ in raw_tracks[1:]:
        c_pts = [float(smp["ts"]) for smp in c_tsl if smp.get("ts") is not None]
        if c_pts:
            raw_ivs.append((min(c_pts), max(c_pts)))
    raw_ivs.sort(key=lambda iv: (iv[0], iv[1]))
    merged_ivs: List[Tuple[float, float]] = []
    for a_v, b_v in raw_ivs:
        if merged_ivs and a_v <= merged_ivs[-1][1]:
            merged_ivs[-1] = (merged_ivs[-1][0], max(merged_ivs[-1][1], b_v))
        else:
            merged_ivs.append((a_v, b_v))
    idle_gaps = [
        (all_ts[i - 1], all_ts[i])
        for i in range(1, len(all_ts))
        if (all_ts[i] - all_ts[i - 1]) >= HUMAN_IDLE_GAP_THRESHOLD_SEC
    ]
    active_ivs: List[Tuple[float, float]] = []
    for a_v, b_v in merged_ivs:
        cur_a = a_v
        for g_s, g_e in idle_gaps:
            if g_s >= cur_a and g_e <= b_v:
                if g_s > cur_a:
                    active_ivs.append((cur_a, g_s))
                cur_a = g_e
        if b_v > cur_a:
            active_ivs.append((cur_a, b_v))
    active_span = sum(b_v - a_v for a_v, b_v in active_ivs)
    if active_ivs and active_span > 0:
        dur_sec = round(max(float(final_summary.get("durationSec") or 0.0), active_span), 1)
    else:
        span_ts = (tmax - tmin) if (tmin is not None and tmax is not None and tmax > tmin) else 0.0
        if span_ts >= HUMAN_IDLE_GAP_THRESHOLD_SEC and float(final_summary.get("durationSec") or 0.0) > 0:
            dur_sec = round(float(final_summary["durationSec"]), 1)
        else:
            dur_sec = round(max(float(final_summary.get("durationSec") or 0.0), span_ts), 1)

    def _pos(ts_v: Any, idx: int, total_n: int) -> Tuple[float, float]:
        if active_ivs and active_span > 0 and ts_v is not None and dur_sec > 0:
            tf = float(ts_v)
            off = 0.0
            for a_i, b_i in active_ivs:
                if tf <= a_i:
                    break
                off += min(b_i, tf) - a_i
            off = max(0.0, min(dur_sec, off))
            return round((off / dur_sec) * 100.0, 2), round(off, 1)
        if tmin is not None and ts_v is not None and dur_sec > 0 and tmax is not None and tmax > tmin:
            ratio = max(0.0, min(1.0, (float(ts_v) - tmin) / (tmax - tmin)))
            return round(ratio * 100.0, 2), round(ratio * dur_sec, 1)
        pct = round((idx / max(1, total_n - 1)) * 100.0, 2) if total_n > 1 else 0.0
        return pct, round((pct / 100.0) * dur_sec, 1)

    boot_items = [
        {"id": str(a["id"]), "name": str(a["name"]), "scopeLabel": str(a.get("scopeLabel") or "Rule"), "path": str(a.get("path") or "")}
        for a in awakened
        if a.get("triggerKind") == "auto_injected"
    ]
    boot_names = [b["name"] for b in boot_items]

    raw_bins = [0.0] * 32
    lanes: List[Dict[str, Any]] = []
    steps_out: List[Dict[str, Any]] = []

    for t_idx, (h, role_en, st_lbl, tsl, tr_run, step_cnt) in enumerate(raw_tracks):
        is_root = t_idx == 0
        events: List[Dict[str, Any]] = []
        pts: List[Tuple[float, str]] = []
        woken_track: List[str] = []
        n_smp = len(tsl)

        for idx, smp in enumerate(tsl):
            step_n = int(smp.get("step") or idx)
            turn_n = int(smp.get("turn") or 1)
            pct, off_sec = _pos(smp.get("ts"), idx, n_smp)
            bi = min(31, max(0, int((pct / 100.0) * 31.999)))
            raw_bins[bi] += 1.0 + float(int(smp.get("tools") or 0)) * 1.4 + min(6.0, float(int(smp.get("outTok") or 0)) / 300.0)

            eff_wakes: List[str] = []
            raw_wk_iter = list(smp.get("wakes") or [])
            if is_root and extra_step_wakes and step_n in extra_step_wakes:
                for ewk in extra_step_wakes[step_n]:
                    if ewk not in raw_wk_iter:
                        raw_wk_iter.append(ewk)
            for wk in raw_wk_iter:
                wk_raw = str(wk).strip()
                if not wk_raw:
                    continue
                if (
                    valid_wake_slugs is not None
                    and not wk_raw.startswith("mcp:")
                    and wk_raw.lower() not in valid_wake_slugs
                    and slugify_id(wk_raw, fallback="") not in valid_wake_slugs
                ):
                    continue
                wk_s = (
                    (skill_display_map.get(wk_raw.lower()) or skill_display_map.get(slugify_id(wk_raw, fallback="")) or wk_raw)
                    if (skill_display_map and not wk_raw.startswith("mcp:"))
                    else wk_raw
                )
                if wk_s not in eff_wakes:
                    eff_wakes.append(wk_s)
                if wk_s not in woken_track:
                    woken_track.append(wk_s)
                events.append({
                    "id": f"{h}:wake:{step_n}:{wk_s}",
                    "kind": "wake",
                    "pct": pct,
                    "offsetSec": off_sec,
                    "stepIndex": step_n,
                    "turnIndex": turn_n,
                    "label": wk_s,
                    "summary": f"Awakened {wk_s}",
                    "cmd": "",
                    "exitCode": None,
                    "stderrExcerpt": "",
                })

            cat = "none"
            raw_cmd_full = str(smp.get("fullCmd") or smp.get("lastCmd") or "").strip()
            cmd_truncated = bool(smp.get("cmdTruncated") or smp.get("approxToolCalls"))
            cmd_s = scrub_sensitive_text(raw_cmd_full)[:160]
            _risk_ord = {"safe": 0, "write": 1, "exec": 2, "unknown": 3, "danger": 4}

            def _pick_higher_risk(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
                if a is None:
                    return b
                if b is None:
                    return a
                ra = (_risk_ord.get(str(a.get("highestRisk") or "safe"), 0), 1 if a.get("truncated") else 0, 0 if a.get("parseStatus") == "complete" else 1)
                rb = (_risk_ord.get(str(b.get("highestRisk") or "safe"), 0), 1 if b.get("truncated") else 0, 0 if b.get("parseStatus") == "complete" else 1)
                return b if rb > ra else a

            step_cmd_risk: Optional[Dict[str, Any]] = None
            all_cmds_raw = smp.get("allCmds") if isinstance(smp.get("allCmds"), list) else []
            if all_cmds_raw:
                for c_item in all_cmds_raw:
                    c_str = str(c_item.get("cmd") or "").strip() if isinstance(c_item, dict) else str(c_item or "").strip()
                    c_tr = bool((c_item.get("truncated") if isinstance(c_item, dict) else False) or cmd_truncated)
                    if c_str and c_str != "background task":
                        step_cmd_risk = _pick_higher_risk(step_cmd_risk, _lazy_analyze_command_risk(c_str, truncated=c_tr))
            elif raw_cmd_full and raw_cmd_full != "background task":
                step_cmd_risk = _lazy_analyze_command_risk(raw_cmd_full, truncated=cmd_truncated)
            if step_cmd_risk is None and smp.get("approxToolCalls"):
                step_cmd_risk = _lazy_analyze_command_risk("", truncated=True)
            raw_ec = smp.get("exitCode")
            exit_c: Optional[int] = raw_ec if (isinstance(raw_ec, int) and not isinstance(raw_ec, bool)) else None
            stderr_s = ""
            tools_l = [str(tn) for tn in (smp.get("toolNames") or ()) if tn]
            gap_s = float(smp.get("gapSec") or 0.0)
            out_tok = int(smp.get("outTok") or 0)
            last_tool = str(smp.get("lastTool") or "")
            step_kind = str(smp.get("stepKind") or ("tool" if (tools_l or cmd_s) else "system"))
            prev_s = scrub_sensitive_text(str(smp.get("preview") or "").strip())[:180]
            if cmd_s:
                sum_s = f"Ran {cmd_s[:80]}"
            elif tools_l:
                sum_s = f"Used {', '.join(tools_l[:3])}" + (f" · {prev_s[:72]}" if prev_s and not smp.get("files") and not smp.get("readFiles") else "")
            elif step_kind == "user":
                sum_s = f"User: {prev_s[:96]}" if prev_s else "User prompt"
            elif step_kind == "reply":
                sum_s = f"Reply: {prev_s[:96]}" if prev_s else (f"Model response ({out_tok} tok)" if out_tok > 0 else "Model response")
            elif step_kind == "progress":
                sum_s = f"Plan: {prev_s[:96]}" if prev_s else "Task progress update"
            elif step_kind == "cmd_result":
                sum_s = f"Exit {exit_c}: {prev_s[:88]}" if (exit_c is not None and prev_s) else (f"Exit {exit_c}" if exit_c is not None else (prev_s[:96] or "Command output"))
            elif step_kind == "tool_result":
                if last_tool and prev_s:
                    sum_s = f"Result ({last_tool}): {prev_s[:84]}"
                elif last_tool:
                    sum_s = f"Result ({last_tool})"
                else:
                    sum_s = f"Result: {prev_s[:92]}" if prev_s else "Tool output"
            else:
                sum_s = prev_s[:96] if prev_s else (f"Awakened {', '.join(eff_wakes[:2])}" if eff_wakes else "Runtime event")

            if isinstance(fo := smp.get("fail"), dict):
                cat = _cat_for(fo, step_n, is_root)
                rcmd = str(fo.get("fullCmd") or fo.get("cmd") or fo.get("tool") or "").strip()
                rcmd_trunc = bool(fo.get("cmdTruncated") or cmd_truncated)
                if rcmd:
                    cmd_s = scrub_sensitive_text(rcmd)[:160]
                    if rcmd != "background task":
                        step_cmd_risk = _pick_higher_risk(step_cmd_risk, _lazy_analyze_command_risk(rcmd, truncated=rcmd_trunc))
                if isinstance(fo.get("exitCode"), int) and not isinstance(fo.get("exitCode"), bool):
                    exit_c = fo.get("exitCode")
                stderr_s = scrub_sensitive_text(str(fo.get("stderrExcerpt") or ""))[:360]
                fsum = scrub_sensitive_text(str(fo.get("summary") or "").strip())[:200]
                if fsum and fsum != "命令执行异常":
                    sum_s = fsum
                elif cat != "benign":
                    sum_s = "Command execution failed"
                ev_lbl = (
                    f"Exit {exit_c}" if (cat == "error" and exit_c is not None)
                    else ("Blocked" if cat == "permission" else ("Probe" if cat == "benign" else (f"Slow {int(round(gap_s))}s" if cat == "timeout" else "Error")))
                )
                events.append({
                    "id": f"{h}:{cat}:{step_n}",
                    "kind": cat,
                    "pct": pct,
                    "offsetSec": off_sec,
                    "stepIndex": step_n,
                    "turnIndex": turn_n,
                    "label": ev_lbl,
                    "summary": sum_s,
                    "cmd": cmd_s,
                    "exitCode": exit_c,
                    "stderrExcerpt": stderr_s,
                })
            elif gap_s >= 60.0:
                cat = "timeout"
                lbl_t = f"Slow {int(gap_s // 60)}m" if gap_s >= 120.0 else f"Slow {int(round(gap_s))}s"
                sum_s = f"Step latency {_fmt_dur(gap_s)}"
                events.append({
                    "id": f"{h}:timeout:{step_n}",
                    "kind": "timeout",
                    "pct": pct,
                    "offsetSec": off_sec,
                    "stepIndex": step_n,
                    "turnIndex": turn_n,
                    "label": lbl_t,
                    "summary": sum_s,
                    "cmd": cmd_s or "step-latency",
                    "exitCode": exit_c,
                    "stderrExcerpt": "",
                })

            t_files: List[str] = []
            for raw_fp in smp.get("files") or ():
                rel_fp, _ = _normalize_read_rel_path(str(raw_fp), matched_ws, home_dir, extra_workspaces=extra_workspaces)
                if rel_fp and rel_fp not in t_files:
                    t_files.append(rel_fp)

            r_files: List[str] = []
            for raw_rf in smp.get("readFiles") or ():
                s_rf = str(raw_rf)
                if _is_mounted_skill_doc_path(s_rf):
                    continue
                rel_rf, _ = _normalize_read_rel_path(s_rf, matched_ws, home_dir, extra_workspaces=extra_workspaces)
                if rel_rf and rel_rf not in r_files:
                    r_files.append(rel_rf)

            woken_only = [w for w in eff_wakes if not w.startswith("mcp:")]
            turn_sk_list = list(turn_skills_map.get(turn_n, ())) if (is_root and turn_skills_map is not None) else list(woken_only)
            perm_flags = [str(pf) for pf in (smp.get("permFlags") or ()) if pf]
            if cat == "permission" and "blocked" not in perm_flags:
                perm_flags.append("blocked")

            pt_state = "error" if cat in ("error", "permission") else ("live" if (tr_run and idx == n_smp - 1) else "active")
            pts.append((pct, pt_state))
            steps_out.append({
                "id": f"{h}:{step_n}",
                "pct": pct,
                "offsetSec": off_sec,
                "handle": h,
                "role": role_en,
                "model": str(smp.get("model") or ""),
                "turnIndex": turn_n,
                "stepIndex": step_n,
                "stepKind": step_kind,
                "preview": prev_s,
                "outTok": out_tok,
                "lastTool": last_tool,
                "category": cat if cat != "none" else ("wake" if eff_wakes else "none"),
                "summary": sum_s,
                "activeSkills": [*boot_names, *turn_sk_list],
                "wokenSkills": woken_only,
                "turnSkills": turn_sk_list,
                "permFlags": perm_flags,
                "toolNames": tools_l,
                "cmd": cmd_s,
                **({"commandRisk": step_cmd_risk} if step_cmd_risk is not None else {}),
                "exitCode": exit_c,
                "stderrExcerpt": stderr_s,
                "touchedFiles": t_files,
                "readFiles": r_files,
                "durationSec": round(gap_s, 1),
            })

        intervals: List[Dict[str, Any]] = []
        if pts:
            merge_gap = max(6.5, 115.0 / max(4, n_smp))
            cur_s, cur_e, cur_st = pts[0][0], pts[0][0], pts[0][1]
            for p_x, p_st in pts[1:]:
                if (p_x - cur_e) <= merge_gap:
                    cur_e = p_x
                    if p_st == "error" or (p_st == "live" and cur_st != "error"):
                        cur_st = p_st
                else:
                    intervals.append({"startPct": round(cur_s, 2), "endPct": round(min(100.0, max(cur_e, cur_s + 2.4)), 2), "state": cur_st})
                    cur_s, cur_e, cur_st = p_x, p_x, p_st
            if tr_run:
                cur_e = max(cur_e, 98.5)
                if cur_st != "error":
                    cur_st = "live"
            intervals.append({"startPct": round(cur_s, 2), "endPct": round(min(100.0, max(cur_e, cur_s + 2.4)), 2), "state": cur_st})
        elif tr_run:
            intervals.append({"startPct": 92.0, "endPct": 100.0, "state": "live"})
        elif step_cnt > 0 and not is_root:
            intervals.append({"startPct": 12.0, "endPct": 78.0, "state": "active"})

        if len(events) > 1:
            events.sort(key=lambda ev_it: (float(ev_it["pct"]), int(ev_it["stepIndex"])))
            min_gap = min(3.8, 92.0 / max(1, len(events)))
            xs = [max(1.5, min(98.5, float(ev_it["pct"]))) for ev_it in events]
            for i_ev in range(1, len(xs)):
                if xs[i_ev] < xs[i_ev - 1] + min_gap:
                    xs[i_ev] = xs[i_ev - 1] + min_gap
            if xs[-1] > 98.5:
                xs[-1] = 98.5
                for i_ev in range(len(xs) - 2, -1, -1):
                    if xs[i_ev] > xs[i_ev + 1] - min_gap:
                        xs[i_ev] = max(1.5, xs[i_ev + 1] - min_gap)
            for i_ev, ev_it in enumerate(events):
                ev_it["pct"] = round(xs[i_ev], 2)

        lanes.append({
            "id": f"lane-{slugify_id(h)}",
            "handle": h,
            "role": role_en,
            "status": st_lbl,
            "isRunning": tr_run,
            "stepCount": step_cnt,
            "intervals": intervals,
            "events": events,
        })

    peak = max(raw_bins) if raw_bins else 0.0
    sparkline = [round(max(8.0, (v / peak) * 100.0), 1) if (peak > 0 and v > 0) else 0.0 for v in raw_bins]
    steps_out.sort(key=lambda r: (float(r["pct"]), int(r["stepIndex"]), str(r["handle"])))
    if not steps_out:
        steps_out.append({
            "id": f"{root_h}:0",
            "pct": 0.0,
            "offsetSec": 0.0,
            "handle": root_h,
            "role": root_r,
            "model": "",
            "turnIndex": 1,
            "stepIndex": 0,
            "category": "none",
            "summary": "Session initialized",
            "activeSkills": boot_names,
            "toolNames": [],
            "cmd": "",
            "exitCode": None,
            "stderrExcerpt": "",
            "touchedFiles": [],
            "readFiles": [],
            "durationSec": 0.0,
        })

    return {
        "durationSec": dur_sec,
        "isRunning": is_running,
        "sparkline": sparkline,
        "bootItems": boot_items,
        "lanes": lanes,
        "steps": steps_out,
    }


def _build_equipment_chips(home_dir: pathlib.Path, gemini_dir: pathlib.Path, matched_ws: Optional[WorkspaceNode], global_items: Sequence[GlobalItem], awakened: Sequence[AwakenedItem], audit_findings: Sequence[Dict[str, Any]], dup_skill_slugs: Set[str], mcp_invocations: Set[str]) -> Tuple[List[EquipmentChip], Dict[str, int]]:
    badge_map = {"skill_shadow_conflict": "SHADOW", "symlink_skill_ignored": "SYMLINK", "manifest_path_error": "PATH ERR", "dangling_symlink": "STALE", "broken_mcp": "BROKEN"}
    meta_map = {"skill_shadow_conflict": "Shadowed by conflicting skill copy", "symlink_skill_ignored": "Symlink ignored by runtime", "manifest_path_error": "Manifest path invalid or out of root", "dangling_symlink": "Dangling symlink target missing", "broken_mcp": "Configured MCP command or script missing"}
    f_by_path, sk_f_by_slug, mcp_f_by_name = {}, {}, {}
    for f in audit_findings:
        cat, fp = str(f.get("category") or ""), str(f.get("path") or "")
        if fp:
            f_by_path[fp] = f
            try:
                f_by_path[os.path.realpath(fp)] = f
            except OSError:
                pass_noop = fp
        if cat in ("skill_shadow_conflict", "symlink_skill_ignored", "manifest_path_error", "dangling_symlink"):
            slug = str((f.get("fixPayload") if isinstance(f.get("fixPayload"), dict) else {}).get("slug") or "").strip().lower()
            if not slug and fp:
                p = pathlib.Path(fp)
                slug = (p.parent.name if p.name == "SKILL.md" else p.name).lower()
            if slug:
                sk_f_by_slug.setdefault(slug, f)
        elif cat == "broken_mcp":
            ts, fid = str(f.get("title") or ""), str(f.get("id") or "")
            for sep in ("：", ":"):
                if sep in ts and (srv := ts.split(sep, 1)[1].strip().lower()):
                    mcp_f_by_name[srv] = f
                    break
            for pre in ("audit-mcp-", "audit-broken-mcp-"):
                if fid.startswith(pre):
                    mcp_f_by_name[fid[len(pre) :].lower()] = f

    def _f_for(pstr: str) -> Optional[Dict[str, Any]]:
        if not pstr:
            return None
        try:
            return f_by_path.get(pstr) or f_by_path.get(os.path.realpath(pstr))
        except OSError:
            return f_by_path.get(pstr)

    def _attach(chip: EquipmentChip, f: Dict[str, Any]) -> EquipmentChip:
        chip.update({"findingId": str(f.get("id") or ""), "fixable": bool(f.get("fixable")), "fixAction": str(f.get("fixAction") or ""), "fixLabel": str(f.get("fixLabel") or ""), "fixPayload": dict(f["fixPayload"]) if isinstance(f.get("fixPayload"), dict) else {}})
        return chip

    chips, seen = [], set()
    if global_items and global_items[0].get("kind") == "rule" and int(global_items[0].get("lines") or 0) > 0:
        gi0, gp = global_items[0], str(global_items[0].get("fullPath") or "")
        fm = _f_for(gp)
        anom = fm is not None and fm.get("category") == "dangling_symlink"
        c: EquipmentChip = {"id": f"equip-rule-{gi0['id']}", "name": "GEMINI.md", "kind": "RULE", "state": "anomaly" if anom else "active", "usedInRun": not anom, "badge": badge_map.get(str(fm["category"]), "DRIFT") if anom and fm else "ALWAYS", "meta": meta_map.get(str(fm["category"]), "Configuration drift detected") if anom and fm else f"Always-on · {gi0['lines']} lines", "scopeLabel": "Global", "filePath": gp}
        chips.append(_attach(c, fm) if anom and fm else c)
        seen.add(("RULE", "gemini.md"))

    for m in (matched_ws.get("mounts", []) if matched_ws else ()):
        if m.get("kind") != "rule" or not (rn := str(m.get("shortName") or "").strip()) or ("RULE", rn.lower()) in seen:
            continue
        seen.add(("RULE", rn.lower()))
        rp = str(m.get("fullPath") or "")
        fm = _f_for(rp)
        anom = fm is not None and fm.get("category") == "dangling_symlink"
        c = {"id": f"equip-rule-{m['id']}", "name": rn, "kind": "RULE", "state": "anomaly" if anom else "active", "usedInRun": not anom, "badge": badge_map.get(str(fm["category"]), "DRIFT") if anom and fm else "ALWAYS", "meta": meta_map.get(str(fm["category"]), "Configuration drift detected") if anom and fm else f"Always-on · {m.get('lines') or 0} lines", "scopeLabel": "Workspace", "filePath": rp}
        chips.append(_attach(c, fm) if anom and fm else c)

    scope_map = {"workspace": "Workspace", "global": "Global", "plugin": "Plugin", "builtin": "Built-in"}
    for it in awakened:
        if it.get("scopeLabel") in ("全局规则", "工作区规则", "Global Rule", "Workspace Rule") or it.get("name") in ("GEMINI.md 全局规则", "Global Rules (GEMINI.md)"):
            continue
        if not (sn := str(it.get("name") or "").strip()) or ("SKILL", sn.lower()) in seen:
            continue
        seen.add(("SKILL", sn.lower()))
        sp, fm, was = str(it.get("path") or ""), (_f_for(str(it.get("path") or "")) or sk_f_by_slug.get(sn.lower())), bool(it.get("triggered"))
        slbl = scope_map.get(str(it.get("scope") or ""), "Global")
        ol = str(it.get("originLabel") or "")
        oen = "Built-in" if ol in ("Built-in", "官方内置") else ("Official plugin" if ol in ("Official Plugin", "Official plugin", "官方插件") else ("External" if it.get("origin") == "external" or ol in ("External", "外部安装") else ("Official" if it.get("origin") == "official" else "Custom")))
        if fm is not None:
            cs = str(fm.get("category") or "")
            chips.append(_attach({"id": f"equip-skill-{it['id']}", "name": sn, "kind": "SKILL", "state": "anomaly", "usedInRun": was, "badge": badge_map.get(cs, "DRIFT"), "meta": meta_map.get(cs, "Configuration drift detected"), "scopeLabel": slbl, "filePath": sp}, fm))
        elif sn in dup_skill_slugs:
            chips.append({"id": f"equip-skill-{it['id']}", "name": sn, "kind": "SKILL", "state": "anomaly", "usedInRun": was, "badge": "DUP ×2", "meta": "Mounted globally + workspace", "scopeLabel": "Workspace", "filePath": sp, "fixable": False})
        else:
            chips.append({"id": f"equip-skill-{it['id']}", "name": sn, "kind": "SKILL", "state": "active" if was else "idle", "usedInRun": was, "badge": "CALLED" if was else "IDLE", "meta": f"{oen} · {'Called in run' if was else '0 calls · idle'}", "scopeLabel": slbl, "filePath": sp})

    for gi in global_items:
        if gi.get("kind") != "mcp" or not (sn := str(gi.get("title") or "").replace("MCP · ", "").strip()) or ("MCP", sn.lower()) in seen:
            continue
        seen.add(("MCP", sn.lower()))
        fm = mcp_f_by_name.get(sn.lower()) or mcp_f_by_name.get(slugify_id(sn))
        inv = sn.lower() in mcp_invocations or slugify_id(sn) in mcp_invocations
        if fm is not None:
            chips.append(_attach({"id": f"equip-mcp-{gi['id']}", "name": sn, "kind": "MCP", "state": "anomaly", "usedInRun": inv, "badge": "BROKEN", "meta": meta_map["broken_mcp"], "scopeLabel": "Global", "filePath": str(gi.get("fullPath") or "")}, fm))
        else:
            chips.append({"id": f"equip-mcp-{gi['id']}", "name": sn, "kind": "MCP", "state": "active" if inv else "idle", "usedInRun": inv, "badge": "CALLED" if inv else "IDLE", "meta": "MCP server · Called in run" if inv else "0 calls · idle", "scopeLabel": "Global", "filePath": str(gi.get("fullPath") or "")})

    for sl in sorted(mcp_invocations):
        if ("MCP", sl) not in seen:
            seen.add(("MCP", sl))
            chips.append({"id": f"equip-mcp-invoked-{slugify_id(sl)}", "name": sl, "kind": "MCP", "state": "active", "usedInRun": True, "badge": "CALLED", "meta": "Plugin MCP · Called in run", "scopeLabel": "Plugin", "filePath": ""})

    from .config_scanner import scan_configured_hooks
    for ih, hk in enumerate(scan_configured_hooks(home_dir, gemini_dir, ws_path=pathlib.Path(matched_ws["fullPath"]) if matched_ws else None)):
        hn = str(hk.get("name") or f"hook-{ih + 1}")
        if ("HOOK", hn.lower()) not in seen:
            seen.add(("HOOK", hn.lower()))
            chips.append({"id": f"equip-hook-{slugify_id(hn)}-{ih}", "name": hn, "kind": "HOOK", "state": "idle", "usedInRun": False, "badge": "HOOKED", "meta": str(hk.get("commandSummary") or hn)[:180], "scopeLabel": "Workspace" if str(hk.get("scopeLabel") or "") in ("空间", "Workspace") else "Global", "filePath": str(hk.get("filePath") or "")})

    s_rank, k_rank = {"anomaly": 0, "active": 1, "idle": 2}, {"RULE": 0, "SKILL": 1, "HOOK": 2, "MCP": 3}
    chips.sort(key=lambda c: (s_rank.get(str(c.get("state") or "idle"), 2), k_rank.get(str(c.get("kind") or "MCP"), 3), str(c.get("name") or "").lower()))
    return chips, {st: sum(1 for c in chips if c.get("state") == st) for st in ("active", "anomaly", "idle")}


def _build_deliverables_and_tmp(parsed: Mapping[str, Any], child_parsed_map: Mapping[str, Mapping[str, Any]], matched_ws: Optional[WorkspaceNode], home_dir: pathlib.Path, artifacts: Sequence[ArtifactRef], is_running: bool, total_turns: int, child_handle_map: Optional[Mapping[str, str]] = None, extra_workspaces: Sequence[WorkspaceNode] = ()) -> Tuple[List[DeliverableWafer], List[TmpDraftFile]]:
    merged: Dict[str, Dict[str, Any]] = {}
    def _merge(stats: Mapping[str, Mapping[str, Any]], actor: str = "") -> None:
        for wp, rec in stats.items():
            if not wp or _is_ephemeral_tmp_write(wp, matched_ws):
                continue
            rel = _normalize_multi_ws_modified_rel_path(wp, matched_ws, home_dir, extra_workspaces)
            k = rel or wp
            if k not in merged:
                merged[k] = {"relPath": rel, "fullPath": wp, "addLines": int(rec.get("addLines") or 0), "delLines": int(rec.get("delLines") or 0), "editCount": int(rec.get("editCount") or 1), "lastTurn": int(rec.get("lastTurn") or 1), "approx": bool(rec.get("approx")), "actor": actor, "editedByRoot": not bool(actor)}
            else:
                c = merged[k]
                c["addLines"] += int(rec.get("addLines") or 0)
                c["delLines"] += int(rec.get("delLines") or 0)
                c["editCount"] += int(rec.get("editCount") or 1)
                c["lastTurn"] = max(int(c["lastTurn"]), int(rec.get("lastTurn") or 1))
                c["approx"] = bool(c["approx"] or rec.get("approx"))
                if not actor:
                    c["editedByRoot"] = True
                elif not c.get("actor") and not c.get("editedByRoot"):
                    c["actor"] = actor
    _merge(parsed.get("writeStats") or {})
    handles = child_handle_map or {}
    for ch_id, cp in child_parsed_map.items():
        _merge(cp.get("writeStats") or {}, actor=str(handles.get(ch_id) or f"@{ch_id[:8]}"))

    deliverables, artifact_deliverables, tmp_files, seen_d, final_t = [], [], [], set(), max(1, total_turns)
    for rec in merged.values():
        rn, fn = str(rec["relPath"]).replace("\\", "/"), str(rec["fullPath"]).replace("\\", "/")
        base = pathlib.PurePosixPath(rn).name or pathlib.Path(rec["fullPath"]).name
        if rn == ".tmp" or rn.startswith((".tmp/", "tmp/")) or "/scratch/" in fn:
            tmp_files.append({"basename": base, "relPath": rn, "fullPath": str(rec["fullPath"]), "editCount": int(rec["editCount"])})
            continue
        al, dl = int(rec["addLines"]), int(rec["delLines"])
        if al == 0 and dl == 0:
            al = 1
        is_brain_art = _is_brain_artifact_path(str(rec["fullPath"]), home_dir)
        seen_d.update((fn, rn))
        wafer: DeliverableWafer = {
            "basename": base, "relPath": rn, "fullPath": str(rec["fullPath"]), "addLines": al, "delLines": dl,
            "editCount": int(rec["editCount"]), "isArtifact": is_brain_art, "live": bool((not is_brain_art) and is_running and int(rec["lastTurn"]) >= final_t),
            **({"approx": True} if rec.get("approx") else {}),
            **({"actor": str(rec["actor"])} if not rec.get("editedByRoot") and rec.get("actor") else {}),
        }
        if is_brain_art:
            artifact_deliverables.append(wafer)
        else:
            deliverables.append(wafer)
    for art in artifacts:
        if not (af := str(art.get("path") or "")) or (afn := af.replace("\\", "/")) in seen_d:
            continue
        seen_d.add(afn)
        ap = pathlib.Path(af)
        if display_path(ap, home_dir).replace("\\", "/") in seen_d:
            continue
        artifact_deliverables.append({"basename": ap.name, "relPath": display_path(ap, home_dir), "fullPath": af, "addLines": max(1, line_count(ap)), "delLines": 0, "editCount": 1, "isArtifact": True, "live": False})
    deliverables.extend(artifact_deliverables)
    return deliverables, tmp_files


def _load_full_tool_calls_by_step(
    full_path: pathlib.Path,
    needed: Set[int],
    *,
    byte_budget: int = FULL_TRANSCRIPT_BYTE_BUDGET,
    max_line_bytes: int = MAX_FULL_TRANSCRIPT_LINE_BYTES,
    io_error_flag: Optional[List[bool]] = None,
) -> Tuple[Dict[int, List[Dict[str, Any]]], Set[int]]:
    if not needed:
        return {}, set(needed)
    try:
        if full_path.is_symlink() or not full_path.is_file():
            return {}, set(needed)
        parent_real = os.path.realpath(str(full_path.parent)).rstrip(os.sep)
        full_real = os.path.realpath(str(full_path))
        if os.path.dirname(full_real) != parent_real:
            return {}, set(needed)
    except OSError:
        if io_error_flag is not None:
            io_error_flag.append(True)
        return {}, set(needed)
    hydrated, approx, bread = {}, set(), 0
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(full_path), flags)
        try:
            st_f = os.fstat(fd)
            if not stat.S_ISREG(st_f.st_mode):
                os.close(fd)
                return {}, set(needed)
        except OSError:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb", buffering=1024 * 1024) as fh:
            for rb in fh:
                if not rb:
                    continue
                rb_len = len(rb)
                bread += rb_len
                if bread > byte_budget:
                    break
                if rb_len > max_line_bytes:
                    if (ms := _FULL_STEP_INDEX_BYTES_RE.search(rb[:512])) and int(ms.group(1)) in needed:
                        approx.add(int(ms.group(1)))
                    continue
                if b'"tool_calls"' not in rb and b"\\u" not in rb:
                    continue
                # Fast prefix check without copying large lines via rb.strip()
                if rb.startswith(b'{"step_index":'):
                    p_end = 14
                    while p_end < rb_len and 48 <= rb[p_end] <= 57:
                        p_end += 1
                    if p_end > 14 and p_end < rb_len and rb[p_end] in (44, 125):
                        if int(rb[14:p_end]) not in needed and b'"step_index"' not in rb[p_end:]:
                            continue
                st = rb.strip()
                if not st.startswith(b"{"):
                    continue
                if not rb.startswith(b'{"step_index":') and st.startswith(b'{"step_index":'):
                    p_end = 14
                    st_len = len(st)
                    while p_end < st_len and 48 <= st[p_end] <= 57:
                        p_end += 1
                    if p_end > 14 and p_end < st_len and st[p_end] in (44, 125):
                        if int(st[14:p_end]) not in needed and b'"step_index"' not in st[p_end:]:
                            continue
                try:
                    try:
                        st_txt = st.decode("utf-8")
                    except UnicodeDecodeError:
                        if io_error_flag is not None:
                            io_error_flag.append(True)
                        st_txt = st.decode("utf-8", errors="replace")
                    obj = json.loads(st_txt)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(obj, dict) and isinstance(si := obj.get("step_index"), int) and not isinstance(si, bool) and si in needed and isinstance(tcs := obj.get("tool_calls"), list):
                    hydrated[si] = [tc for tc in tcs if isinstance(tc, dict)]
                    if len(hydrated) >= len(needed):
                        break
    except OSError as exc:
        if io_error_flag is not None:
            io_error_flag.append(True)
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return hydrated, approx | (set(needed) - set(hydrated))


def _skip_shell_line_continuations(text: str, idx: int) -> int:
    n = len(text)
    while idx + 1 < n and text[idx] == "\\":
        if text[idx + 1] == "\n":
            idx += 2
        elif text[idx + 1] == "\r" and idx + 2 < n and text[idx + 2] == "\n":
            idx += 3
        else:
            break
    return idx


def _scan_bg_shell_command_end(tail: str) -> int:
    """Single-pass O(N) incremental shell boundary scanner for exit-code-first background messages.

    Advances through line continuations (`\\<LF>` / `\\<CRLF>`), unclosed quotes (`'`, `"`, `$'`),
    multiline substitutions (`$(...)`, backticks), multiline subshells/groups (`(...)`, `{ ... }`),
    and trailing or continuation-split binary operators (`&&`, `||`, `|`, `|&`),
    while respecting `# ...` shell comments after word-delimiting metacharacters so apostrophes
    in comments never swallow trailing output.
    """
    n = len(tail)
    i = 0
    stack: List[str] = []  # frames: "'", "$'", '"', "`", ")", "}"
    escaped = False
    in_comment = False
    at_word_start = True
    pending_op = False

    while i < n:
        ch = tail[i]
        nxt = tail[i + 1] if i + 1 < n else ""

        if in_comment:
            if ch == "\n":
                in_comment = False
                if not stack and not pending_op:
                    return i
                at_word_start = True
            i += 1
            continue

        if escaped:
            if ch == "\r" and nxt == "\n":
                escaped = False
                i += 2
                continue
            escaped = False
            if ch != "\n":
                at_word_start = False
                pending_op = False
            i += 1
            continue

        top = stack[-1] if stack else ""

        if top == "'":
            if ch == "'":
                stack.pop()
            i += 1
            continue

        if top == "$'":
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                stack.pop()
            i += 1
            continue

        if top == "`":
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "`":
                stack.pop()
            i += 1
            continue

        if top == '"':
            if ch == "\\":
                if nxt == "\n":
                    i += 2
                    continue
                if nxt == "\r" and i + 2 < n and tail[i + 2] == "\n":
                    i += 3
                    continue
                escaped = True
                i += 1
                continue
            if ch == "$":
                nxt_i = _skip_shell_line_continuations(tail, i + 1)
                if nxt_i < n and tail[nxt_i] == "(":
                    stack.append(")")
                    at_word_start = True
                    pending_op = False
                    i = nxt_i + 1
                    continue
                i = nxt_i
                continue
            if ch == "`":
                stack.append("`")
                i += 1
                continue
            if ch == '"':
                stack.pop()
            i += 1
            continue

        # Unquoted context (top-level or inside `$(...)`, `(...)`, `{ ... }`)
        if ch == "\n":
            if not stack and not pending_op:
                return i
            at_word_start = True
            i += 1
            continue
        if ch == "\r" and nxt == "\n":
            if not stack and not pending_op:
                return i
            at_word_start = True
            i += 2
            continue
        if ch in (" ", "\t", "\v", "\f"):
            at_word_start = True
            i += 1
            continue
        if ch == "#" and at_word_start:
            in_comment = True
            i += 1
            continue
        if ch == "\\":
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and tail[i + 2] == "\n":
                i += 3
                continue
            escaped = True
            at_word_start = False
            pending_op = False
            i += 1
            continue
        if ch == "$":
            nxt_i = _skip_shell_line_continuations(tail, i + 1)
            if nxt_i < n and tail[nxt_i] == "'":
                stack.append("$'")
                at_word_start = False
                pending_op = False
                i = nxt_i + 1
                continue
            if nxt_i < n and tail[nxt_i] == "(":
                stack.append(")")
                at_word_start = True
                pending_op = False
                i = nxt_i + 1
                continue
            pending_op = False
            at_word_start = False
            i = nxt_i
            continue
        if ch == "'":
            stack.append("'")
            at_word_start = False
            pending_op = False
            i += 1
            continue
        if ch == '"':
            stack.append('"')
            at_word_start = False
            pending_op = False
            i += 1
            continue
        if ch == "`":
            stack.append("`")
            at_word_start = False
            pending_op = False
            i += 1
            continue
        if ch == "(":
            stack.append(")")
            at_word_start = True
            pending_op = False
            i += 1
            continue
        if ch == ")":
            if top == ")":
                stack.pop()
            at_word_start = True
            pending_op = False
            i += 1
            continue
        if ch == "{" and at_word_start:
            nxt_i = _skip_shell_line_continuations(tail, i + 1)
            if nxt_i < n and tail[nxt_i] in (" ", "\t", "\v", "\f", "\n", "\r"):
                stack.append("}")
                at_word_start = True
                pending_op = False
                i = nxt_i
                continue
        if ch == "}" and top == "}" and at_word_start:
            stack.pop()
            at_word_start = True
            pending_op = False
            i += 1
            continue
        # Pending binary operators that validly continue onto the next line in POSIX shell: `&&`, `||`, `|`, `|&`
        # (including operators split across backslash-newline continuations, e.g. `&\\\n&`, `|\\\n&`, `|\\\n|`)
        if ch == "&":
            nxt_i = _skip_shell_line_continuations(tail, i + 1)
            if nxt_i < n and tail[nxt_i] == "&":
                pending_op = True
                at_word_start = True
                i = nxt_i + 1
                continue
            pending_op = False
            at_word_start = True
            i = nxt_i
            continue
        if ch == "|":
            nxt_i = _skip_shell_line_continuations(tail, i + 1)
            if nxt_i < n and tail[nxt_i] in ("|", "&"):
                pending_op = True
                at_word_start = True
                i = nxt_i + 1
                continue
            pending_op = True
            at_word_start = True
            i = nxt_i
            continue
        if ch == ";":
            pending_op = False
            at_word_start = True
            i += 1
            continue

        pending_op = False
        at_word_start = False
        i += 1

    return n


def _match_bg_quoted_cmd(txt: str) -> str:
    r"""O(N) multiline-safe extractor for leading `Command \`...\` exited with code N` messages."""
    if not txt or "exited with code" not in txt.lower():
        return ""
    stripped = txt.lstrip()
    if _BG_CMD_AFTER_HEAD_RE.match(stripped):
        return ""
    m_start = _BG_CMD_QUOTED_START_RE.match(stripped)
    if m_start is None:
        m_start = _BG_CMD_QUOTED_START_RE.search(stripped)
        if m_start is None or "\n" in stripped[: m_start.start()]:
            return ""
    q = m_start.group(1)
    m_end = re.search(re.escape(q) + r"\s+exited\s+with\s+code\s+-?\d+", stripped[m_start.end() :], re.I)
    if m_end is not None:
        cand = stripped[m_start.end() : m_start.end() + m_end.start()].strip()
        if cand and not cand.lower().startswith("exited with code") and cand.lower() != "command":
            return cand
    return ""


def _extract_bg_command_from_system_msg(content: str) -> str:
    txt = content or ""
    stripped = txt.lstrip()
    if (m_head := _BG_CMD_AFTER_HEAD_RE.match(stripped)):
        tail = stripped[m_head.end() :]
        end_idx = _scan_bg_shell_command_end(tail)
        c = tail[:end_idx].strip()
        if len(c) >= 2 and c[0] == c[-1] and c[0] in ("`", '"', "'"):
            c = c[1:-1].strip()
        if c and not c.lower().startswith("exited with code") and c.lower() != "command":
            return c
    if (quoted := _match_bg_quoted_cmd(txt)):
        return quoted
    if (m_head_any := _BG_CMD_AFTER_HEAD_RE.search(txt)):
        tail = txt[m_head_any.end() :]
        end_idx = _scan_bg_shell_command_end(tail)
        c = tail[:end_idx].strip()
        if len(c) >= 2 and c[0] == c[-1] and c[0] in ("`", '"', "'"):
            c = c[1:-1].strip()
        if c and not c.lower().startswith("exited with code") and c.lower() != "command":
            return c
    if (m := _BG_CMD_FIELD_RE.search(txt)):
        c = m.group(1).strip()
        if len(c) >= 2 and c[0] == c[-1] and c[0] in ("`", '"', "'"):
            c = c[1:-1].strip()
        if c and not c.lower().startswith("exited with code") and c.lower() != "command":
            return c
    return "background task"


def _empty_transcript_result() -> Dict[str, Any]:
    return {
        "models": [], "modelCounts": Counter(), "toolCounts": Counter(), "inputTokens": 0, "cacheReadTokens": 0, "outputTokens": 0,
        "firstUserInput": "", "firstTs": None, "workspaceHints": [], "toolPathHints": [], "skillReads": [],
        "fileReads": [], "artifactsTouched": [], "repoWrites": [], "writeStats": {}, "mcpInvocations": set(),
        "mcpCallCounts": Counter(), "toolPrefixes": Counter(), "promptMentions": [], "promptMentionEvents": [],
        "connectedFolders": [], "cmdCwds": [], "permEvents": [],
        "stepSamples": [], "cmdEvents": [], "rawTurns": [], "swarmTitle": "", "swarmWorkers": {},
        "subagents": [], "boardPosts": [], "hasSwarmTool": False, "stepCount": 0, "approx": False,
        "upstreamRetries": 0,
    }


def _resolve_transcript_cache_home(real_tp: str, cache_home: Optional[pathlib.Path] = None) -> Optional[pathlib.Path]:
    if cache_home is not None:
        try:
            base = pathlib.Path(cache_home).expanduser()
            cdir = base / ".agent-lens"
            if not cdir.is_symlink() and cdir.is_dir():
                return base
        except OSError:
            return None
        return None
    if is_path_under_home(pathlib.Path(real_tp)):
        return pathlib.Path.home()
    return None


def _serialize_transcript_tel(res: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "workspaceHints": list(res.get("workspaceHints") or ()),
        "toolPathHints": list(res.get("toolPathHints") or ()),
        "skillReads": list(res.get("skillReads") or ()),
        "promptMentions": [[str(p), ts] for p, ts in (res.get("promptMentions") or ())],
        "mcpCallCounts": dict(res.get("mcpCallCounts") or {}),
        "mcpInvocations": sorted(str(x) for x in (res.get("mcpInvocations") or ())),
        "toolPrefixes": dict(res.get("toolPrefixes") or {}),
        "repoWrites": [[str(wp), int(ti)] for wp, ti in (res.get("repoWrites") or ())],
        "writeStats": dict(res.get("writeStats") or {}),
        "approx": bool(res.get("approx")),
    }


def _deserialize_transcript_tel(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    try:
        res = _empty_transcript_result()
        res["workspaceHints"] = [str(x) for x in (raw.get("workspaceHints") or ())]
        res["toolPathHints"] = [str(x) for x in (raw.get("toolPathHints") or ())]
        res["skillReads"] = [dict(x) for x in (raw.get("skillReads") or ()) if isinstance(x, dict)]
        res["promptMentions"] = [
            (str(x[0]), x[1])
            for x in (raw.get("promptMentions") or ())
            if isinstance(x, (list, tuple)) and len(x) >= 2
        ]
        res["mcpCallCounts"] = Counter({str(k): int(v) for k, v in (raw.get("mcpCallCounts") or {}).items()})
        res["mcpInvocations"] = {str(x) for x in (raw.get("mcpInvocations") or ())}
        res["toolPrefixes"] = Counter({str(k): int(v) for k, v in (raw.get("toolPrefixes") or {}).items()})
        res["repoWrites"] = [
            (str(x[0]), int(x[1]))
            for x in (raw.get("repoWrites") or ())
            if isinstance(x, (list, tuple)) and len(x) >= 2
        ]
        res["writeStats"] = {str(k): dict(v) for k, v in (raw.get("writeStats") or {}).items() if isinstance(v, dict)}
        res["approx"] = bool(raw.get("approx"))
        return res
    except (TypeError, ValueError, KeyError, IndexError):
        return None


def _serialize_transcript_full(res: Mapping[str, Any]) -> Dict[str, Any]:
    out = dict(res)
    out["modelCounts"] = dict(res.get("modelCounts") or {})
    out["toolCounts"] = dict(res.get("toolCounts") or {})
    out["mcpInvocations"] = sorted(str(x) for x in (res.get("mcpInvocations") or ()))
    out["mcpCallCounts"] = dict(res.get("mcpCallCounts") or {})
    out["toolPrefixes"] = dict(res.get("toolPrefixes") or {})
    out["repoWrites"] = [[str(wp), int(ti)] for wp, ti in (res.get("repoWrites") or ())]
    out["promptMentions"] = [[str(p), ts] for p, ts in (res.get("promptMentions") or ())]
    out["connectedFolders"] = [[str(p), int(s), int(t)] for p, s, t in (res.get("connectedFolders") or ())]
    out["cmdCwds"] = [[str(p), int(t), int(s)] for p, t, s in (res.get("cmdCwds") or ())]
    ser_turns: List[Dict[str, Any]] = []
    for rt in res.get("rawTurns") or ():
        if isinstance(rt, Mapping):
            t_copy = dict(rt)
            t_copy["toolCounts"] = dict(rt.get("toolCounts") or {})
            t_copy["spawnedWorkers"] = sorted(str(x) for x in (rt.get("spawnedWorkers") or ()))
            ser_turns.append(t_copy)
    out["rawTurns"] = ser_turns
    return out


def _deserialize_transcript_full(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    try:
        res = _empty_transcript_result()
        res.update(raw)
        res["modelCounts"] = Counter({str(k): int(v) for k, v in (raw.get("modelCounts") or {}).items()})
        res["toolCounts"] = Counter({str(k): int(v) for k, v in (raw.get("toolCounts") or {}).items()})
        res["mcpInvocations"] = {str(x) for x in (raw.get("mcpInvocations") or ())}
        res["mcpCallCounts"] = Counter({str(k): int(v) for k, v in (raw.get("mcpCallCounts") or {}).items()})
        res["toolPrefixes"] = Counter({str(k): int(v) for k, v in (raw.get("toolPrefixes") or {}).items()})
        res["repoWrites"] = [
            (str(x[0]), int(x[1]))
            for x in (raw.get("repoWrites") or ())
            if isinstance(x, (list, tuple)) and len(x) >= 2
        ]
        res["promptMentions"] = [
            (str(x[0]), x[1])
            for x in (raw.get("promptMentions") or ())
            if isinstance(x, (list, tuple)) and len(x) >= 2
        ]
        res["connectedFolders"] = [
            (str(x[0]), int(x[1]), int(x[2]))
            for x in (raw.get("connectedFolders") or ())
            if isinstance(x, (list, tuple)) and len(x) >= 3
        ]
        res["cmdCwds"] = [
            (str(x[0]), int(x[1]), int(x[2]))
            for x in (raw.get("cmdCwds") or ())
            if isinstance(x, (list, tuple)) and len(x) >= 3
        ]
        deser_turns: List[Dict[str, Any]] = []
        for rt in raw.get("rawTurns") or ():
            if isinstance(rt, dict):
                t_copy = dict(rt)
                t_copy["toolCounts"] = Counter({str(k): int(v) for k, v in (rt.get("toolCounts") or {}).items()})
                t_copy["spawnedWorkers"] = {str(x) for x in (rt.get("spawnedWorkers") or ())}
                deser_turns.append(t_copy)
        res["rawTurns"] = deser_turns
        return res
    except (TypeError, ValueError, KeyError, IndexError):
        return None


def _parse_transcript_lite_events(events: Sequence[Dict[str, Any]], is_child: bool, result: Dict[str, Any]) -> None:
    """Extract config-usage telemetry metadata through the exact JSONL state machine without step previews or scrubbing."""
    turn_count = 0
    cur_turn_idx = 0
    auto_seq = 0
    ws_hints = result["workspaceHints"]
    ws_hints_seen: Set[str] = set()
    tp_hints = result["toolPathHints"]
    tp_hints_seen: Set[str] = set()
    skill_reads = result["skillReads"]
    prompt_mentions = result["promptMentions"]
    mcp_invocations = result["mcpInvocations"]
    mcp_call_counts = result["mcpCallCounts"]
    tool_prefixes = result["toolPrefixes"]
    repo_writes = result["repoWrites"]
    write_stats = result["writeStats"]
    skill_read_tools = ("read_file", "view_file", "view_file_outline", "load_file")

    for ev in events:
        si = ev.get("step_index")
        valid_si = isinstance(si, int) and not isinstance(si, bool)
        s_num = si if valid_si else auto_seq
        if not valid_si:
            auto_seq += 1

        ev_ts_loaded = False
        ev_ts_val: Optional[float] = None

        def _get_ev_ts() -> Optional[float]:
            nonlocal ev_ts_loaded, ev_ts_val
            if not ev_ts_loaded:
                ev_ts_val = parse_iso_timestamp(str(ev.get("created_at") or ""))
                ev_ts_loaded = True
            return ev_ts_val

        ws_paths = ev.get("workspacePaths")
        if isinstance(ws_paths, list):
            for wp in ws_paths:
                if isinstance(wp, str) and wp and wp not in ws_hints_seen:
                    ws_hints_seen.add(wp)
                    ws_hints.append(wp)
        raw_cwd = ev.get("Cwd") or ev.get("cwd")
        if raw_cwd and (tcwd := _as_str(raw_cwd)).startswith("/") and tcwd not in ws_hints_seen:
            ws_hints_seen.add(tcwd)
            ws_hints.append(tcwd)

        ev_type = str(ev.get("type") or "")
        raw_content = ev.get("content") or ev.get("error")
        ev_content = str(raw_content) if raw_content else ""
        ev_approx = bool(ev.get("_approx_tool_calls"))

        if ev_content and "connected the following local folders" in ev_content:
            for mcf in _CONNECTED_FOLDERS_RE.finditer(ev_content):
                for rfp in mcf.group(1).split(","):
                    if (fc := rfp.strip().strip("'\"")).startswith("/") and fc not in ws_hints_seen:
                        ws_hints_seen.add(fc)
                        ws_hints.append(fc)

        if ev_type == "USER_INPUT":
            has_req = "<USER_REQUEST>" in ev_content
            if not ("<SYSTEM_MESSAGE>" in ev_content and not has_req):
                s_u, fp_u, _ = _extract_user_request_full(ev_content)
                if s_u:
                    for pm in _PROMPT_SKILL_TOKEN_RE.findall(fp_u):
                        prompt_mentions.append((pm.lower(), _get_ev_ts()))
                    if not is_child:
                        turn_count += 1
                        cur_turn_idx = turn_count
        elif isinstance(uin := (ev.get("lastUserInput") or ev.get("userMessage") or ""), str) and len(uin.strip()) >= 2:
            s_u, fp_u, _ = _extract_user_request_full(uin)
            if s_u:
                for pm in _PROMPT_SKILL_TOKEN_RE.findall(fp_u):
                    prompt_mentions.append((pm.lower(), _get_ev_ts()))
                if not is_child and cur_turn_idx == 0:
                    turn_count += 1
                    cur_turn_idx = turn_count

        raw_calls = ev.get("tool_calls")
        calls = [tc for tc in raw_calls if isinstance(tc, dict)] if isinstance(raw_calls, list) else []
        if isinstance(ltc := ev.get("toolCall"), dict) and ltc.get("name"):
            calls.append(ltc)

        if calls and not is_child and cur_turn_idx == 0:
            turn_count += 1
            cur_turn_idx = turn_count

        if ev_content and "<" in ev_content:
            for m_pb in _PREACTIVATED_BLOCK_RE.finditer(ev_content):
                for m_pt in _PREACTIVATED_TOKEN_RE.finditer(m_pb.group(1)):
                    raw_psk = (m_pt.group(1) or m_pt.group(2) or "").strip()
                    if not raw_psk:
                        continue
                    p_pref = raw_psk.split(":", 1)[0].strip().lower() if ":" in raw_psk else ""
                    c_psk = raw_psk.split(":", 1)[1].strip() if ":" in raw_psk else raw_psk
                    if not c_psk:
                        continue
                    skill_reads.append({
                        "path": f"builtin://{c_psk}/SKILL.md" if p_pref == "system" else f"{c_psk}/SKILL.md",
                        "slug": c_psk.lower(), "prefix": p_pref, "step": s_num, "tool": "preactivated",
                        "ts": _get_ev_ts(), "isSkillFile": True,
                    })

        for tc in calls:
            raw_tn = str(tc.get("name") or "")
            if ":" in raw_tn:
                pre_tn = raw_tn.split(":", 1)[0].strip().lower()
                if pre_tn and pre_tn not in ("client", "default_api", "system"):
                    tool_prefixes[pre_tn] += 1
            tname = raw_tn.split(":", 1)[1] if raw_tn.startswith(("client:", "default_api:")) else raw_tn
            targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}

            if (ms := _extract_mcp_server_from_tool(tname)):
                mcp_invocations.add(ms)
                mcp_call_counts[ms] += 1
            elif tname == "execute_mcp":
                srv_m = _as_str(targs.get("ServerName") or targs.get("server_name") or targs.get("serverName")).strip().lower()
                if srv_m:
                    mcp_invocations.add(srv_m)
                    mcp_call_counts[srv_m] += 1

            raw_tcwd = targs.get("Cwd") or targs.get("cwd")
            if raw_tcwd and (cv := _as_str(raw_tcwd)).startswith("/") and cv not in ws_hints_seen:
                ws_hints_seen.add(cv)
                ws_hints.append(cv)

            if len(tp_hints) < 16:
                for pk in ("SearchPath", "SearchDirectory", "DirectoryPath", "AbsolutePath", "TargetFile", "Path", "path"):
                    if pk in targs and (tpv := _as_str(targs.get(pk)).strip()).startswith("/"):
                        tpl = tpv.replace("\\", "/").lower()
                        if not any(ig in tpl for ig in ("/.gemini/antigravity/brain/", "/.gemini/tasks/", "/.agents/", "/.claude/", "/.codex/")) and not tpl.endswith(("/skill.md", "/gemini.md")) and tpv not in tp_hints_seen:
                            tp_hints_seen.add(tpv)
                            tp_hints.append(tpv)

            if tname in _WRITE_TOOL_NAMES and (wp := _as_str(targs.get("Path") or targs.get("TargetFile") or targs.get("AbsolutePath") or targs.get("path"))):
                wl = wp.replace("\\", "/").lower()
                is_scratch = "/brain/" in wl and "/scratch/" in wl
                if ("/brain/" not in wl and "/.gemini/antigravity/brain/" not in wl) or is_scratch:
                    wt_i = cur_turn_idx if cur_turn_idx > 0 else max(1, turn_count)
                    if not is_scratch:
                        repo_writes.append((wp, wt_i))
                    if wp not in write_stats:
                        write_stats[wp] = {"addLines": 0, "delLines": 0, "editCount": 1, "lastTurn": wt_i, "approx": ev_approx}
                    else:
                        we = write_stats[wp]
                        we["editCount"] += 1
                        we["lastTurn"] = max(we["lastTurn"], wt_i)
                        we["approx"] = bool(we["approx"] or ev_approx)

            if tname in skill_read_tools and (fp := _as_str(targs.get("Path") or targs.get("AbsolutePath") or targs.get("File") or targs.get("file_path") or targs.get("path"))):
                is_skill_flag = bool(unquote_arg(targs.get("IsSkillFile")))
                if fp.endswith(("/SKILL.md", "\\SKILL.md")) or is_skill_flag:
                    sk_slug = pathlib.Path(fp.replace("\\", "/")).parent.name or pathlib.Path(fp).stem
                    skill_reads.append({
                        "path": fp, "slug": sk_slug.lower() if sk_slug else "", "step": si,
                        "tool": tname, "ts": _get_ev_ts(), "isSkillFile": is_skill_flag,
                    })
            elif tname in ("lookup_skills", "get_skill_resources"):
                raw_sk_list = unquote_arg(targs.get("skill_names") or targs.get("skillNames")) if tname == "lookup_skills" else [_as_str(targs.get("name") or targs.get("skill_name"))]
                sk_items = raw_sk_list if isinstance(raw_sk_list, list) else ([raw_sk_list] if isinstance(raw_sk_list, str) else [])
                for r_sk in sk_items:
                    s_sk = str(r_sk or "").strip()
                    if not s_sk:
                        continue
                    sk_pref = s_sk.split(":", 1)[0].strip().lower() if ":" in s_sk else ""
                    clean_sk = s_sk.split(":", 1)[1].strip() if ":" in s_sk else s_sk
                    if not clean_sk:
                        continue
                    sr_path = f"builtin://{clean_sk}/SKILL.md" if sk_pref == "system" else f"{clean_sk}/SKILL.md"
                    skill_reads.append({
                        "path": sr_path, "slug": clean_sk.lower(), "prefix": sk_pref,
                        "step": si, "tool": tname, "ts": _get_ev_ts(),
                    })


_LITE_LINE_KEEP_TOKENS = (
    b'"tool_calls"',
    b'"toolCall"',
    b'"USER_INPUT"',
    b'"workspacePaths"',
    b'"Cwd"',
    b'"cwd"',
    b'"lastUserInput"',
    b'"userMessage"',
    b"connected the following local folders",
    b"preactivated_skills",
    b"user_selected_skills",
    b"PREACTIVATED_SKILLS",
    b"USER_SELECTED_SKILLS",
    b"\\u",
)


def _serialize_transcript_sum(res: Mapping[str, Any]) -> Dict[str, Any]:
    ser_turns: List[Dict[str, Any]] = []
    for rt in res.get("rawTurns") or ():
        if isinstance(rt, Mapping):
            ser_turns.append({
                "turnIndex": int(rt.get("turnIndex") or 0),
                "startTs": rt.get("startTs"),
                "endTs": rt.get("endTs"),
                "prevTs": rt.get("prevTs"),
                "maxStepGapSec": float(rt.get("maxStepGapSec") or 0.0),
                "activeDurationSec": float(rt.get("activeDurationSec") or 0.0),
                "maxActiveStepGapSec": float(rt.get("maxActiveStepGapSec") or 0.0),
                "humanWaitCount": int(rt.get("humanWaitCount") or 0),
                "humanWaitSec": float(rt.get("humanWaitSec") or 0.0),
                "startStep": rt.get("startStep"),
                "endStep": rt.get("endStep"),
                "errorCount": int(rt.get("errorCount") or 0),
                "errorSummaries": list(rt.get("errorSummaries") or ()),
            })
    return {
        "stepCount": int(res.get("stepCount") or 0),
        "firstTs": res.get("firstTs"),
        "firstUserInput": str(res.get("firstUserInput") or ""),
        "workspaceHints": list(res.get("workspaceHints") or ()),
        "toolPathHints": list(res.get("toolPathHints") or ()),
        "repoWrites": [[str(wp), int(ti)] for wp, ti in (res.get("repoWrites") or ())],
        "cmdEvents": list(res.get("cmdEvents") or ()),
        "rawTurns": ser_turns,
        "approx": bool(res.get("approx")),
        "upstreamRetries": int(res.get("upstreamRetries") or 0),
    }


def _deserialize_transcript_sum(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    try:
        res = _empty_transcript_result()
        res["stepCount"] = int(raw.get("stepCount") or 0)
        res["firstTs"] = raw.get("firstTs")
        res["firstUserInput"] = str(raw.get("firstUserInput") or "")
        res["workspaceHints"] = [str(x) for x in (raw.get("workspaceHints") or ())]
        res["toolPathHints"] = [str(x) for x in (raw.get("toolPathHints") or ())]
        res["repoWrites"] = [
            (str(x[0]), int(x[1]))
            for x in (raw.get("repoWrites") or ())
            if isinstance(x, (list, tuple)) and len(x) >= 2
        ]
        res["cmdEvents"] = [dict(x) for x in (raw.get("cmdEvents") or ()) if isinstance(x, dict)]
        deser_turns: List[Dict[str, Any]] = []
        for rt in raw.get("rawTurns") or ():
            if isinstance(rt, dict):
                deser_turns.append({
                    "turnIndex": int(rt.get("turnIndex") or 0),
                    "startTs": rt.get("startTs"),
                    "endTs": rt.get("endTs"),
                    "prevTs": rt.get("prevTs"),
                    "maxStepGapSec": float(rt.get("maxStepGapSec") or 0.0),
                    "activeDurationSec": float(rt.get("activeDurationSec") or 0.0),
                    "maxActiveStepGapSec": float(rt.get("maxActiveStepGapSec") or 0.0),
                    "humanWaitCount": int(rt.get("humanWaitCount") or 0),
                    "humanWaitSec": float(rt.get("humanWaitSec") or 0.0),
                    "userPrompt": "",
                    "fullPrompt": "",
                    "slashCommand": "",
                    "startStep": rt.get("startStep"),
                    "endStep": rt.get("endStep"),
                    "models": [],
                    "skillReads": [],
                    "toolCallCount": 0,
                    "toolCounts": Counter(),
                    "fileReads": [],
                    "artifactsTouched": [],
                    "repoWrites": [],
                    "errorCount": int(rt.get("errorCount") or 0),
                    "errorSummaries": [str(x) for x in (rt.get("errorSummaries") or ())],
                    "spawnedWorkers": set(),
                })
        res["rawTurns"] = deser_turns
        res["approx"] = bool(raw.get("approx"))
        res["upstreamRetries"] = int(raw.get("upstreamRetries") or 0)
        return res
    except (TypeError, ValueError, KeyError, IndexError):
        return None


def _parse_transcript_summary_events(events: Sequence[Dict[str, Any]], is_child: bool, result: Dict[str, Any]) -> None:
    """Exact same state machine as full transcript parse, skipping unused display preview strings & step maps."""
    cur_turn: Optional[Dict[str, Any]] = None
    pending_cmds: deque = deque()
    last_tc: Optional[Dict[str, Any]] = None
    ws_hints = result["workspaceHints"]
    ws_hints_seen: Set[str] = set()
    tp_hints = result["toolPathHints"]
    tp_hints_seen: Set[str] = set()
    repo_writes = result["repoWrites"]
    cmd_events = result["cmdEvents"]
    raw_turns = result["rawTurns"]

    def _new_sum_turn(ts: Optional[float], step: Optional[int]) -> Dict[str, Any]:
        rt = {
            "turnIndex": len(raw_turns) + 1,
            "startTs": ts,
            "endTs": ts,
            "prevTs": ts,
            "maxStepGapSec": 0.0,
            "activeDurationSec": 0.0,
            "maxActiveStepGapSec": 0.0,
            "humanWaitCount": 0,
            "humanWaitSec": 0.0,
            "userPrompt": "",
            "fullPrompt": "",
            "slashCommand": "",
            "startStep": step,
            "endStep": step,
            "models": [],
            "skillReads": [],
            "toolCallCount": 0,
            "toolCounts": Counter(),
            "fileReads": [],
            "artifactsTouched": [],
            "repoWrites": [],
            "errorCount": 0,
            "errorSummaries": [],
            "spawnedWorkers": set(),
        }
        raw_turns.append(rt)
        return rt

    for ev in events:
        si = ev.get("step_index")
        valid_si = isinstance(si, int) and not isinstance(si, bool)
        if valid_si and si + 1 > result["stepCount"]:
            result["stepCount"] = si + 1
        created_at = ev.get("created_at")
        ev_ts = parse_iso_timestamp(str(created_at)) if created_at else None
        if ev_ts is not None and result["firstTs"] is None:
            result["firstTs"] = ev_ts

        ws_paths = ev.get("workspacePaths")
        if isinstance(ws_paths, list):
            for wp in ws_paths:
                if isinstance(wp, str) and wp and wp not in ws_hints_seen:
                    ws_hints_seen.add(wp)
                    ws_hints.append(wp)
        raw_cwd = ev.get("Cwd") or ev.get("cwd")
        if raw_cwd and (tcwd := _as_str(raw_cwd)).startswith("/") and tcwd not in ws_hints_seen:
            ws_hints_seen.add(tcwd)
            ws_hints.append(tcwd)

        ev_type = str(ev.get("type") or "")
        ev_status = str(ev.get("status") or "").upper()
        raw_content = ev.get("content") or ev.get("error")
        ev_content = str(raw_content) if raw_content else ""

        if ev_content and "connected the following local folders" in ev_content:
            for mcf in _CONNECTED_FOLDERS_RE.finditer(ev_content):
                for rfp in mcf.group(1).split(","):
                    if (fc := rfp.strip().strip("'\"")).startswith("/") and fc not in ws_hints_seen:
                        ws_hints_seen.add(fc)
                        ws_hints.append(fc)

        if ev_type == "USER_INPUT":
            has_req = "<USER_REQUEST>" in ev_content
            if has_req:
                pending_cmds.clear()
                last_tc = None
            if not ("<SYSTEM_MESSAGE>" in ev_content and not has_req):
                s_u, _, _ = _extract_user_request_full(ev_content)
                if s_u:
                    if not result["firstUserInput"]:
                        result["firstUserInput"] = s_u[:80]
                    if not is_child:
                        cur_turn = _new_sum_turn(ev_ts, si if valid_si else None)
        elif isinstance(uin := (ev.get("lastUserInput") or ev.get("userMessage") or ""), str) and len(uin.strip()) >= 2:
            s_u, _, _ = _extract_user_request_full(uin)
            if s_u:
                if not result["firstUserInput"]:
                    result["firstUserInput"] = s_u[:80]
                if not is_child and cur_turn is None:
                    cur_turn = _new_sum_turn(ev_ts, si if valid_si else None)

        if cur_turn is not None:
            if valid_si:
                cur_turn["startStep"] = si if cur_turn["startStep"] is None else min(cur_turn["startStep"], si)
                cur_turn["endStep"] = si if cur_turn["endStep"] is None else max(cur_turn["endStep"], si)
            if ev_ts is not None:
                cur_turn["startTs"] = ev_ts if cur_turn["startTs"] is None else cur_turn["startTs"]
                if cur_turn.get("prevTs") is not None:
                    step_gap = max(0.0, ev_ts - float(cur_turn["prevTs"]))
                    cur_turn["maxStepGapSec"] = max(float(cur_turn["maxStepGapSec"]), step_gap)
                    if step_gap < HUMAN_IDLE_GAP_THRESHOLD_SEC:
                        cur_turn["activeDurationSec"] = float(cur_turn["activeDurationSec"]) + step_gap
                        cur_turn["maxActiveStepGapSec"] = max(float(cur_turn["maxActiveStepGapSec"]), step_gap)
                    else:
                        cur_turn["humanWaitCount"] = int(cur_turn["humanWaitCount"]) + 1
                        cur_turn["humanWaitSec"] = float(cur_turn["humanWaitSec"]) + step_gap
                cur_turn["prevTs"] = cur_turn["endTs"] = ev_ts

        raw_calls = ev.get("tool_calls")
        calls = [tc for tc in raw_calls if isinstance(tc, dict)] if isinstance(raw_calls, list) else []
        if isinstance(ltc := ev.get("toolCall"), dict) and ltc.get("name"):
            calls.append(ltc)

        if calls and not is_child:
            if cur_turn is None:
                cur_turn = _new_sum_turn(ev_ts, si if valid_si else None)
            if valid_si:
                cur_turn["startStep"] = si if cur_turn["startStep"] is None else min(cur_turn["startStep"], si)
                cur_turn["endStep"] = si if cur_turn["endStep"] is None else max(cur_turn["endStep"], si)
        turn_ref = cur_turn
        st_turn = turn_ref["turnIndex"] if turn_ref is not None else max(1, len(raw_turns))

        for tc in calls:
            raw_tn = str(tc.get("name") or "")
            tname = raw_tn.split(":", 1)[1] if raw_tn.startswith(("client:", "default_api:")) else raw_tn
            targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
            raw_tcwd = targs.get("Cwd") or targs.get("cwd")
            if raw_tcwd and (cv := _as_str(raw_tcwd)).startswith("/") and cv not in ws_hints_seen:
                ws_hints_seen.add(cv)
                ws_hints.append(cv)
            if len(tp_hints) < 16:
                for pk in ("SearchPath", "SearchDirectory", "DirectoryPath", "AbsolutePath", "TargetFile", "Path", "path"):
                    if pk in targs and (tpv := _as_str(targs.get(pk)).strip()).startswith("/"):
                        tpl = tpv.replace("\\", "/").lower()
                        if not any(ig in tpl for ig in ("/.gemini/antigravity/brain/", "/.gemini/tasks/", "/.agents/", "/.claude/", "/.codex/")) and not tpl.endswith(("/skill.md", "/gemini.md")) and tpv not in tp_hints_seen:
                            tp_hints_seen.add(tpv)
                            tp_hints.append(tpv)
            if tname in _WRITE_TOOL_NAMES and (wp := _as_str(targs.get("Path") or targs.get("TargetFile") or targs.get("AbsolutePath") or targs.get("path"))):
                wl = wp.replace("\\", "/").lower()
                is_scratch = "/brain/" in wl and "/scratch/" in wl
                if "/brain/" not in wl and "/.gemini/antigravity/brain/" not in wl and not is_scratch:
                    wt_i = turn_ref["turnIndex"] if turn_ref is not None else max(1, len(raw_turns))
                    repo_writes.append((wp, wt_i))
            if tname in ("run_command", "execute_bash"):
                cl = _as_str(targs.get("CommandLine") or targs.get("command") or targs.get("cmd"))
                pending_cmds.append({"cmd": cl, "tool": tname, "step": si if valid_si else 0, "turn": st_turn})
            elif tname:
                last_tc = {"cmd": "", "tool": tname, "step": si if valid_si else 0, "turn": st_turn}

        ex_raw = ev.get("exit_code")
        if isinstance(ex_raw, int) and not isinstance(ex_raw, bool):
            parsed_exit = ex_raw
        elif ev_content and ("code" in ev_content or "CODE" in ev_content or "Code" in ev_content) and "exited with code" in ev_content.lower() and (me := _EXIT_CODE_RE.search(ev_content)):
            parsed_exit = int(me.group(1))
        else:
            parsed_exit = None
        if parsed_exit is None and (ev_type == "ERROR_MESSAGE" or ev_status == "ERROR") and _is_upstream_transport_error(ev_content):
            result["upstreamRetries"] = int(result.get("upstreamRetries") or 0) + 1
            continue
        is_sys = ev_type == "SYSTEM_MESSAGE" or (ev_type == "USER_INPUT" and "<SYSTEM_MESSAGE>" in ev_content and "<USER_REQUEST>" not in ev_content)
        if not (is_sys or parsed_exit is not None or ev_type == "ERROR_MESSAGE" or ev_status == "ERROR" or (ev_type == "GENERIC" and not calls)):
            continue
        low_evc = ev_content.lower() if (is_sys or parsed_exit is not None or ev_type == "ERROR_MESSAGE" or ev_status == "ERROR") else ""
        is_bg_exit = is_sys and ("command exited with code" in low_evc or bool(_match_bg_quoted_cmd(ev_content)))
        if not (is_bg_exit or parsed_exit is not None or ev_type == "ERROR_MESSAGE" or ev_status == "ERROR" or (ev_type == "GENERIC" and not calls)):
            continue
        meta_cmd = _extract_command_from_event_meta(ev)
        matched_cmd = None
        if is_bg_exit:
            ext_bg = _extract_bg_command_from_system_msg(ev_content)
            if meta_cmd or ext_bg != "background task":
                cmd_s = meta_cmd or ext_bg
            elif pending_cmds:
                matched_cmd = pending_cmds.popleft()
                cmd_s = str(matched_cmd.get("cmd") or "").strip()
            else:
                cmd_s = ""
            t_ev = str(ev.get("tool") or (matched_cmd.get("tool") if matched_cmd else "") or "run_command")
        elif parsed_exit is not None or ev_type == "ERROR_MESSAGE" or ev_status == "ERROR":
            if parsed_exit is not None or ev_type == "GENERIC":
                matched_cmd = pending_cmds.popleft() if pending_cmds else (last_tc if last_tc is not None else None)
                if matched_cmd is last_tc:
                    last_tc = None
            else:
                matched_cmd = last_tc if last_tc is not None else (pending_cmds.popleft() if pending_cmds else None)
                if matched_cmd is last_tc:
                    last_tc = None
            cmd_s = str(meta_cmd or (matched_cmd.get("cmd") if matched_cmd else "") or "").strip()
            t_ev = str(ev.get("tool") or (matched_cmd.get("tool") if matched_cmd else "") or "")
        elif ev_type == "GENERIC" and not calls:
            matched_cmd = last_tc if last_tc is not None else None
            if matched_cmd is last_tc:
                last_tc = None
            cmd_s = str(meta_cmd or (matched_cmd.get("cmd") if matched_cmd else "") or "").strip()
            t_ev = str(ev.get("tool") or (matched_cmd.get("tool") if matched_cmd else "") or "")
        else:
            cmd_s, t_ev = meta_cmd, str(ev.get("tool") or "")

        cmd_rec = bool((cmd_s and cmd_s != "background task") or (t_ev and t_ev != "run_command"))
        if not cmd_rec and (parsed_exit is not None or is_bg_exit):
            cmd_s = "background task"

        step_ev = si if valid_si else 0
        ev_turn = cur_turn["turnIndex"] if cur_turn is not None else max(1, len(raw_turns))
        if parsed_exit == 0:
            if (sig := _norm_cmd_sig(cmd_s if cmd_rec else "", "")):
                cmd_events.append({"kind": "command_ok", "sig": sig, "cmd": cmd_s if cmd_rec else "", "turn": ev_turn, "step": step_ev, "summary": ""})
        elif (parsed_exit is not None or ev_type == "ERROR_MESSAGE" or ev_status == "ERROR") and not _is_transcript_noise_failure(ev_content, t_ev, cmd_s):
            is_exit_fail = parsed_exit is not None
            dcat = _classify_command_diagnostic(cmd_s if cmd_rec else "", ev_content, parsed_exit, t_ev)
            sex = _extract_stderr_excerpt(ev_content, ev.get("output"))
            esum = scrub_sensitive_text(_extract_err_summary(ev_content, cmd=cmd_s if cmd_rec else "", exit_code=parsed_exit, output_obj=ev.get("output")))
            sig = _norm_cmd_sig(cmd_s if cmd_rec else "", esum) or (f"exit-{parsed_exit}" if is_exit_fail else "error")
            kind = "command_fail" if is_exit_fail else "error"
            rec_cmd = (cmd_s if cmd_rec else "background task") if is_exit_fail else (cmd_s if cmd_rec else "")
            cmd_events.append({"kind": kind, "sig": sig, "cmd": rec_cmd, "cmdRecorded": cmd_rec, "tool": t_ev, "exitCode": parsed_exit, "stderrExcerpt": sex, "category": dcat, "turn": ev_turn, "step": step_ev, "summary": esum})
            if cur_turn is not None and dcat != "benign":
                cur_turn["errorCount"] += 1
                if len(cur_turn["errorSummaries"]) < 3 and esum not in cur_turn["errorSummaries"]:
                    cur_turn["errorSummaries"].append(esum)


def parse_transcript_file(
    transcript_path: pathlib.Path,
    actor_handle: str = "@coordinator",
    is_child: bool = False,
    *,
    lite_telemetry: bool = False,
    summary_only: bool = False,
    cache_home: Optional[pathlib.Path] = None,
    _batch_puts: Optional[List[Tuple[str, Any, Any]]] = None,
    _diag_out: Optional[List[str]] = None,
) -> Dict[str, Any]:
    result = _empty_transcript_result()
    tp_sig = _readable_file_stat_sig(transcript_path)
    if tp_sig is None:
        if _diag_out is not None and os.path.lexists(str(transcript_path)):
            _diag_out.append("unreadable")
        return result
    real_tp = tp_sig[0]
    full_tp = transcript_path.parent / "transcript_full.jsonl"
    full_sig = _optional_file_stat_sig(full_tp)
    disk_stat_sig = (tp_sig, full_sig)
    t_sig = (tp_sig, full_sig)
    use_summary = bool(summary_only and not lite_telemetry)
    t_key = (
        (real_tp, bool(is_child), "v11-tel")
        if lite_telemetry
        else (
            (real_tp, bool(is_child), "v11-sum")
            if use_summary
            else (real_tp, actor_handle, bool(is_child), "v12")
        )
    )
    with _STORE_CACHE_LOCK:
        if (hit := _PARSED_TRANSCRIPT_CACHE.get(t_key)) is not None and hit[0] == t_sig:
            return hit[1]
        if use_summary:
            for full_actor in (actor_handle, "@coordinator", "@agent-main"):
                fhit = _PARSED_TRANSCRIPT_CACHE.get((real_tp, full_actor, bool(is_child), "v12"))
                if fhit is not None and fhit[0] == t_sig:
                    return fhit[1]

    eff_cache_home = _resolve_transcript_cache_home(real_tp, cache_home=cache_home)
    if lite_telemetry:
        disk_ns, disk_ver = "transcript_tel", "v11"
        disk_key = f"{real_tp}|child={int(bool(is_child))}"
    elif use_summary:
        disk_ns, disk_ver = "transcript_sum_v1", "v2"
        disk_key = f"{real_tp}|child={int(bool(is_child))}"
    else:
        disk_ns, disk_ver = "transcript_full", "v12"
        disk_key = f"{real_tp}|{actor_handle}|child={int(bool(is_child))}"
    if eff_cache_home is not None:
        cached_raw = parse_cache_get(eff_cache_home, disk_ns, disk_ver, disk_key, disk_stat_sig)
        if cached_raw is not None:
            restored = (
                _deserialize_transcript_tel(cached_raw)
                if lite_telemetry
                else (_deserialize_transcript_sum(cached_raw) if use_summary else _deserialize_transcript_full(cached_raw))
            )
            if restored is not None:
                with _STORE_CACHE_LOCK:
                    if len(_PARSED_TRANSCRIPT_CACHE) >= _MAX_TRANSCRIPT_CACHE:
                        for ok in list(_PARSED_TRANSCRIPT_CACHE)[: _MAX_TRANSCRIPT_CACHE // 4]:
                            _PARSED_TRANSCRIPT_CACHE.pop(ok, None)
                    _PARSED_TRANSCRIPT_CACHE[t_key] = (t_sig, restored)
                return restored

    events, trunc_steps = [], set()
    had_parse_error = False
    try:
        with transcript_path.open("rb", buffering=256 * 1024) as fh:
            for raw_ln in fh:
                try:
                    ln = raw_ln.decode("utf-8")
                except UnicodeDecodeError:
                    had_parse_error = True
                    ln = raw_ln.decode("utf-8", errors="replace")
                if ln.endswith("\r\n"):
                    ln = ln[:-2] + "\n"
                if not ln.strip():
                    continue
                if len(ln) > MAX_TRANSCRIPT_LINE_BYTES:
                    had_parse_error = True
                    continue
                try:
                    ev = json.loads(ln)
                except (json.JSONDecodeError, ValueError):
                    had_parse_error = True
                    continue
                if not isinstance(ev, dict):
                    had_parse_error = True
                    continue
                if isinstance(ev.get("truncated_fields"), list) and "tool_calls" in ev["truncated_fields"] and isinstance(ev.get("step_index"), int) and not isinstance(ev["step_index"], bool):
                    trunc_steps.add(ev["step_index"])
                events.append(ev)
    except OSError:
        if _diag_out is not None:
            _diag_out.append("io_error")
        return result

    full_io_err: List[bool] = []
    if trunc_steps:
        hydrated, approx_s = _load_full_tool_calls_by_step(full_tp, trunc_steps, io_error_flag=full_io_err)
        if approx_s:
            result["approx"] = True
        for ev in events:
            if isinstance(ev.get("truncated_fields"), list) and "tool_calls" in ev["truncated_fields"] and isinstance(si := ev.get("step_index"), int) and not isinstance(si, bool):
                if si in hydrated:
                    ev["tool_calls"] = hydrated[si]
                elif si in approx_s:
                    ev["_approx_tool_calls"] = True

    can_cache = not had_parse_error and not full_io_err and not bool(result.get("approx"))
    if not can_cache and _diag_out is not None:
        _diag_out.append("incomplete_or_malformed")

    if lite_telemetry:
        _parse_transcript_lite_events(events, is_child, result)
        if can_cache:
            with _STORE_CACHE_LOCK:
                if len(_PARSED_TRANSCRIPT_CACHE) >= _MAX_TRANSCRIPT_CACHE:
                    for ok in list(_PARSED_TRANSCRIPT_CACHE)[: _MAX_TRANSCRIPT_CACHE // 4]:
                        _PARSED_TRANSCRIPT_CACHE.pop(ok, None)
                _PARSED_TRANSCRIPT_CACHE[t_key] = (t_sig, result)
            if eff_cache_home is not None:
                parse_cache_put(eff_cache_home, disk_ns, disk_ver, disk_key, disk_stat_sig, _serialize_transcript_tel(result))
        return result

    if use_summary:
        _parse_transcript_summary_events(events, is_child, result)
        if can_cache:
            with _STORE_CACHE_LOCK:
                if len(_PARSED_TRANSCRIPT_CACHE) >= _MAX_TRANSCRIPT_CACHE:
                    for ok in list(_PARSED_TRANSCRIPT_CACHE)[: _MAX_TRANSCRIPT_CACHE // 4]:
                        _PARSED_TRANSCRIPT_CACHE.pop(ok, None)
                _PARSED_TRANSCRIPT_CACHE[t_key] = (t_sig, result)
            if eff_cache_home is not None:
                ser_sum = _serialize_transcript_sum(result)
                if _batch_puts is not None:
                    _batch_puts.append((disk_key, disk_stat_sig, ser_sum))
                else:
                    parse_cache_put(eff_cache_home, disk_ns, disk_ver, disk_key, disk_stat_sig, ser_sum)
        return result

    post_seq, last_model, cur_turn, pending_cmds, last_tc, step_map, prev_ts_by_turn, auto_seq = 0, "", None, deque(), None, {}, {}, 0

    def _new_turn(summary: str, full_p: str, scmd: str, ts: Optional[float], step: Optional[int]) -> Dict[str, Any]:
        rt = {"turnIndex": len(result["rawTurns"]) + 1, "startTs": ts, "endTs": ts, "prevTs": ts, "maxStepGapSec": 0.0, "activeDurationSec": 0.0, "maxActiveStepGapSec": 0.0, "humanWaitCount": 0, "humanWaitSec": 0.0, "userPrompt": summary, "fullPrompt": full_p, "slashCommand": scmd, "startStep": step, "endStep": step, "models": [], "skillReads": [], "toolCallCount": 0, "toolCounts": Counter(), "fileReads": [], "artifactsTouched": [], "repoWrites": [], "errorCount": 0, "errorSummaries": [], "spawnedWorkers": set()}
        result["rawTurns"].append(rt)
        return rt

    def _touch_art(fp: str, lst: List[str]) -> None:
        if fp and fp.replace("\\", "/").lower().endswith(".md") and ("/brain/" in fp.replace("\\", "/").lower() or (b := pathlib.Path(fp).name).lower() in _ARTIFACT_LABELS):
            if (bn := pathlib.Path(fp).name) not in lst:
                lst.append(bn)

    def _add_post(pid: str, target: str, tag: str, ts_s: str, summary: str, detail: str) -> None:
        nonlocal post_seq
        post_seq += 1
        result["boardPosts"].append({"id": f"{pid}-{post_seq}", "actor": actor_handle, "target": target, "stepTag": tag, "timestamp": ts_s, "summary": summary, "detail": detail})

    compactions = Compactions()
    for ev in events:
        si = ev.get("step_index")
        valid_si = isinstance(si, int) and not isinstance(si, bool)
        if valid_si and si + 1 > result["stepCount"]:
            result["stepCount"] = si + 1
        created_at = str(ev.get("created_at") or "")
        ev_ts = parse_iso_timestamp(created_at)
        if ev.get("type") == "CHECKPOINT":
            compactions.native(ev, ev_ts)
        if ev_ts is not None and result["firstTs"] is None:
            result["firstTs"] = ev_ts

        for wp in (ev.get("workspacePaths") if isinstance(ev.get("workspacePaths"), list) else ()):
            if isinstance(wp, str) and wp and wp not in result["workspaceHints"]:
                result["workspaceHints"].append(wp)
        if (tcwd := _as_str(ev.get("Cwd") or ev.get("cwd"))).startswith("/") and tcwd not in result["workspaceHints"]:
            result["workspaceHints"].append(tcwd)

        ev_type, ev_status, ev_content, ev_approx = str(ev.get("type") or ""), str(ev.get("status") or "").upper(), str(ev.get("content") or ev.get("error") or ""), bool(ev.get("_approx_tool_calls"))
        new_conn_folders: List[str] = []
        if "connected the following local folders" in ev_content:
            for mcf in _CONNECTED_FOLDERS_RE.finditer(ev_content):
                for rfp in mcf.group(1).split(","):
                    if (fc := rfp.strip().strip("'\"")).startswith("/"):
                        new_conn_folders.append(fc)
                        if fc not in result["workspaceHints"]:
                            result["workspaceHints"].append(fc)

        user_preview_line = ""
        ev_mentions: List[Tuple[str, str]] = []
        if ev_type == "USER_INPUT":
            has_req = "<USER_REQUEST>" in ev_content
            if has_req:
                pending_cmds.clear()
                last_tc = None
            if not ("<SYSTEM_MESSAGE>" in ev_content and not has_req):
                s_u, fp_u, sc_u = _extract_user_request_full(ev_content)
                if s_u:
                    user_preview_line = _clean_step_preview(s_u)
                    result["firstUserInput"] = result["firstUserInput"] or s_u[:80]
                    for pm in _PROMPT_SKILL_TOKEN_RE.findall(fp_u):
                        result["promptMentions"].append((pm.lower(), ev_ts))
                        ev_mentions.append((pm.lower(), ""))
                    if _COMPUTER_USE_MENTION_RE.search(fp_u):
                        ev_mentions.append(("computer-use", "system"))
                    if not is_child:
                        cur_turn = _new_turn(s_u, fp_u, sc_u, ev_ts, si if valid_si else None)
        elif isinstance(uin := (ev.get("lastUserInput") or ev.get("userMessage") or ""), str) and len(uin.strip()) >= 2:
            s_u, fp_u, sc_u = _extract_user_request_full(uin)
            if s_u:
                result["firstUserInput"] = result["firstUserInput"] or s_u[:80]
                for pm in _PROMPT_SKILL_TOKEN_RE.findall(fp_u):
                    result["promptMentions"].append((pm.lower(), ev_ts))
                    ev_mentions.append((pm.lower(), ""))
                if _COMPUTER_USE_MENTION_RE.search(fp_u):
                    ev_mentions.append(("computer-use", "system"))
                if not is_child and cur_turn is None:
                    cur_turn = _new_turn(s_u, fp_u, sc_u, ev_ts, si if valid_si else None)

        if cur_turn is not None:
            if valid_si:
                cur_turn["startStep"] = si if cur_turn["startStep"] is None else min(cur_turn["startStep"], si)
                cur_turn["endStep"] = si if cur_turn["endStep"] is None else max(cur_turn["endStep"], si)
            if ev_ts is not None:
                cur_turn["startTs"] = ev_ts if cur_turn["startTs"] is None else cur_turn["startTs"]
                if cur_turn.get("prevTs") is not None:
                    step_gap = max(0.0, ev_ts - float(cur_turn["prevTs"]))
                    cur_turn["maxStepGapSec"] = max(float(cur_turn["maxStepGapSec"]), step_gap)
                    if step_gap < HUMAN_IDLE_GAP_THRESHOLD_SEC:
                        cur_turn["activeDurationSec"] = float(cur_turn["activeDurationSec"]) + step_gap
                        cur_turn["maxActiveStepGapSec"] = max(float(cur_turn["maxActiveStepGapSec"]), step_gap)
                    else:
                        cur_turn["humanWaitCount"] = int(cur_turn["humanWaitCount"]) + 1
                        cur_turn["humanWaitSec"] = float(cur_turn["humanWaitSec"]) + step_gap
                cur_turn["prevTs"] = cur_turn["endTs"] = ev_ts

        if isinstance(mn := (ev.get("model") or ev.get("modelName")), str) and (mc := mn.strip()):
            last_model = mc
            result["modelCounts"][mc] += 1
            if mc not in result["models"]:
                result["models"].append(mc)
            if cur_turn is not None and mc not in cur_turn["models"]:
                cur_turn["models"].append(mc)

        for ek, rk in (("input_tokens", "inputTokens"), ("cache_read_tokens", "cacheReadTokens"), ("output_tokens", "outputTokens")):
            if isinstance(v := ev.get(ek), int) and v > 0:
                result[rk] += v

        calls = [tc for tc in (ev.get("tool_calls") if isinstance(ev.get("tool_calls"), list) else ()) if isinstance(tc, dict)]
        if isinstance(ltc := ev.get("toolCall"), dict) and ltc.get("name"):
            calls.append(ltc)

        if calls and not is_child:
            if cur_turn is None:
                fb = result["firstUserInput"] or "Session execution trace"
                cur_turn = _new_turn(fb[:110], fb[:1200], "", ev_ts, si if valid_si else None)
            cur_turn["toolCallCount"] += len(calls)
            if last_model and last_model not in cur_turn["models"]:
                cur_turn["models"].append(last_model)
            if valid_si:
                cur_turn["startStep"] = si if cur_turn["startStep"] is None else min(cur_turn["startStep"], si)
                cur_turn["endStep"] = si if cur_turn["endStep"] is None else max(cur_turn["endStep"], si)
        turn_ref = cur_turn

        s_num = si if valid_si else auto_seq
        if not valid_si:
            auto_seq += 1
        st_turn = turn_ref["turnIndex"] if turn_ref is not None else max(1, len(result["rawTurns"]))
        st_rec = step_map.setdefault(
            s_num,
            {
                "step": s_num, "ts": ev_ts, "tools": 0, "outTok": 0, "gapSec": 0.0, "fail": None,
                "turn": st_turn, "model": last_model, "toolNames": [], "lastCmd": "", "files": [],
                "readFiles": [], "wakes": [], "stepKind": "", "preview": "", "exitCode": None,
                "lastTool": "", "permFlags": [], "allCmds": [], "approxToolCalls": False,
            },
        )
        if ev.get("_approx_tool_calls"):
            st_rec["approxToolCalls"] = True
            st_rec["cmdTruncated"] = True
        st_rec["ts"], st_rec["turn"] = (st_rec["ts"] if st_rec["ts"] is not None else ev_ts), st_turn
        if last_model:
            st_rec["model"] = last_model
        if ev_ts is not None:
            if st_turn in prev_ts_by_turn:
                st_rec["gapSec"] = max(float(st_rec["gapSec"]), max(0.0, ev_ts - prev_ts_by_turn[st_turn]))
            prev_ts_by_turn[st_turn] = ev_ts
        st_rec["tools"] += len(calls)
        if isinstance(ot := ev.get("output_tokens"), int) and not isinstance(ot, bool) and ot > 0:
            st_rec["outTok"] += ot

        def _rec_perm(flag: str, detail_txt: str) -> None:
            if flag not in st_rec["permFlags"]:
                st_rec["permFlags"].append(flag)
            if len(result["permEvents"]) < 64:
                result["permEvents"].append({"kind": flag, "step": s_num, "turn": st_turn, "detail": scrub_sensitive_text(detail_txt)[:160]})

        for fc_p in new_conn_folders:
            if not any(cf_it[0] == fc_p for cf_it in result["connectedFolders"]):
                result["connectedFolders"].append((fc_p, s_num, st_turn))
                if s_num > 1:
                    _rec_perm("folder_grant", fc_p)

        for pm_slug, pm_pref in ev_mentions:
            result["promptMentionEvents"].append({"slug": pm_slug, "prefix": pm_pref, "ts": ev_ts, "step": s_num, "turn": st_turn})

        if user_preview_line:
            if not st_rec["stepKind"]:
                st_rec["stepKind"] = "user"
            if not st_rec["preview"]:
                st_rec["preview"] = user_preview_line

        if "<preactivated_skills>" in ev_content.lower() or "<user_selected_skills>" in ev_content.lower():
            for m_pb in _PREACTIVATED_BLOCK_RE.finditer(ev_content):
                for m_pt in _PREACTIVATED_TOKEN_RE.finditer(m_pb.group(1)):
                    raw_psk = (m_pt.group(1) or m_pt.group(2) or "").strip()
                    if not raw_psk:
                        continue
                    p_pref = raw_psk.split(":", 1)[0].strip().lower() if ":" in raw_psk else ""
                    c_psk = raw_psk.split(":", 1)[1].strip() if ":" in raw_psk else raw_psk
                    if not c_psk:
                        continue
                    sr_pre = {
                        "path": f"builtin://{c_psk}/SKILL.md" if p_pref == "system" else f"{c_psk}/SKILL.md",
                        "slug": c_psk.lower(), "prefix": p_pref, "step": s_num, "tool": "preactivated",
                        "ts": ev_ts, "isSkillFile": True,
                    }
                    result["skillReads"].append(sr_pre)
                    if c_psk not in st_rec["wakes"]:
                        st_rec["wakes"].append(c_psk)
                    if turn_ref is not None:
                        turn_ref["skillReads"].append(sr_pre)

        for tc in calls:
            raw_tn = str(tc.get("name") or "")
            if ":" in raw_tn:
                pre_tn = raw_tn.split(":", 1)[0].strip().lower()
                if pre_tn and pre_tn not in ("client", "default_api", "system"):
                    result["toolPrefixes"][pre_tn] += 1
            tname = raw_tn.split(":", 1)[1] if raw_tn.startswith(("client:", "default_api:")) else raw_tn
            targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
            if tname and tname not in _UI_PROGRESS_PSEUDO_TOOLS:
                st_rec["stepKind"] = "tool"
                result["toolCounts"][tname] += 1
                if turn_ref is not None:
                    turn_ref["toolCounts"][tname] += 1
                if tname not in st_rec["toolNames"] and len(st_rec["toolNames"]) < 6:
                    st_rec["toolNames"].append(tname)
                if not st_rec["preview"]:
                    tp_line = _extract_tool_preview(tname, targs)
                    if tp_line:
                        st_rec["preview"] = tp_line
            elif tname in _UI_PROGRESS_PSEUDO_TOOLS:
                if not st_rec["stepKind"]:
                    st_rec["stepKind"] = "progress"
                if not st_rec["preview"]:
                    tp_prog = _extract_tool_preview(tname, targs)
                    if tp_prog:
                        st_rec["preview"] = tp_prog
            if (ms := _extract_mcp_server_from_tool(tname)):
                result["mcpInvocations"].add(ms)
                result["mcpCallCounts"][ms] += 1
                mcp_tag = f"mcp:{ms}"
                if mcp_tag not in st_rec["wakes"]:
                    st_rec["wakes"].append(mcp_tag)
            elif tname == "execute_mcp":
                srv_m = _as_str(targs.get("ServerName") or targs.get("server_name") or targs.get("serverName")).strip().lower()
                if srv_m:
                    result["mcpInvocations"].add(srv_m)
                    result["mcpCallCounts"][srv_m] += 1
                    mcp_tag = f"mcp:{srv_m}"
                    if mcp_tag not in st_rec["wakes"]:
                        st_rec["wakes"].append(mcp_tag)
            if (cv := _as_str(targs.get("Cwd") or targs.get("cwd"))).startswith("/"):
                if cv not in result["workspaceHints"]:
                    result["workspaceHints"].append(cv)
                result["cmdCwds"].append((cv, st_turn, s_num))
            if tname in ("run_command", "execute_bash"):
                cl_perm = _as_str(targs.get("CommandLine") or targs.get("command") or targs.get("cmd"))
                if bool(unquote_arg(targs.get("RequiresNetworkAccess"))):
                    _rec_perm("network", cl_perm or tname)
                if bool(unquote_arg(targs.get("bypassSandbox") or targs.get("dangerouslyDisableSandbox"))):
                    _rec_perm("sandbox_bypass", cl_perm or tname)
            elif tname == "request_internet_access":
                _rec_perm("network", _as_str(targs.get("reason")) or "request_internet_access")
            elif tname == "connect_folders":
                cf_paths = unquote_arg(targs.get("Paths"))
                if isinstance(cf_paths, list) and cf_paths:
                    for cfp in cf_paths:
                        cfps = str(cfp).strip()
                        if cfps.startswith("/") and not any(cf_it[0] == cfps for cf_it in result["connectedFolders"]):
                            result["connectedFolders"].append((cfps, s_num, st_turn))
                    _rec_perm("folder_grant", ", ".join(str(x) for x in cf_paths[:3]))
            elif tname in ("ask_question", "ask_user"):
                _rec_perm("approval", _extract_tool_preview(tname, targs) or tname)
            if len(result["toolPathHints"]) < 16:
                for pk in ("SearchPath", "SearchDirectory", "DirectoryPath", "AbsolutePath", "TargetFile", "Path", "path"):
                    if pk in targs and (tpv := _as_str(targs.get(pk)).strip()).startswith("/"):
                        tpl = tpv.replace("\\", "/").lower()
                        if not any(ig in tpl for ig in ("/.gemini/antigravity/brain/", "/.gemini/tasks/", "/.agents/", "/.claude/", "/.codex/")) and not tpl.endswith(("/skill.md", "/gemini.md")) and tpv not in result["toolPathHints"]:
                            result["toolPathHints"].append(tpv)

            if tname in _WRITE_TOOL_NAMES and (wp := _as_str(targs.get("Path") or targs.get("TargetFile") or targs.get("AbsolutePath") or targs.get("path"))):
                _touch_art(wp, result["artifactsTouched"])
                if turn_ref is not None:
                    _touch_art(wp, turn_ref["artifactsTouched"])
                wl = wp.replace("\\", "/").lower()
                is_scratch = "/brain/" in wl and "/scratch/" in wl
                if ("/brain/" not in wl and "/.gemini/antigravity/brain/" not in wl) or is_scratch:
                    wt_i = turn_ref["turnIndex"] if turn_ref is not None else max(1, len(result["rawTurns"]))
                    if not is_scratch:
                        result["repoWrites"].append((wp, wt_i))
                        if wp not in st_rec["files"] and len(st_rec["files"]) < 6:
                            st_rec["files"].append(wp)
                        if turn_ref is not None and wp not in turn_ref["repoWrites"]:
                            turn_ref["repoWrites"].append(wp)
                    al, dl = _compute_tool_line_delta(tname, targs, wp)
                    if wp not in result["writeStats"]:
                        result["writeStats"][wp] = {"addLines": al, "delLines": dl, "editCount": 1, "lastTurn": wt_i, "approx": ev_approx}
                    else:
                        we = result["writeStats"][wp]
                        we.update({"addLines": we["addLines"] + al, "delLines": we["delLines"] + dl, "editCount": we["editCount"] + 1, "lastTurn": max(we["lastTurn"], wt_i), "approx": bool(we["approx"] or ev_approx)})

            if tname in ("run_command", "execute_bash"):
                cl = _as_str(targs.get("CommandLine") or targs.get("command") or targs.get("cmd"))
                if cl:
                    is_cl_trunc = bool(len(cl) > 8192 or ev.get("_approx_tool_calls"))
                    cl_for_risk = cl[:MAX_TRANSCRIPT_LINE_BYTES]
                    st_rec["allCmds"].append({"cmd": cl_for_risk, "truncated": is_cl_trunc})
                    if not st_rec.get("fullCmd"):
                        st_rec["fullCmd"] = cl_for_risk
                    st_rec["cmdTruncated"] = bool(st_rec.get("cmdTruncated")) or is_cl_trunc
                    st_rec["lastCmd"] = _scrub_display_prefix(cl, 120)
                pending_cmds.append({"cmd": cl, "tool": tname, "step": si if valid_si else 0, "turn": st_turn})
            elif tname:
                last_tc = {"cmd": "", "tool": tname, "step": si if valid_si else 0, "turn": st_turn}

            if tname in _READ_FILE_TOOL_NAMES and (fp := _as_str(targs.get("Path") or targs.get("AbsolutePath") or targs.get("File") or targs.get("file_path") or targs.get("path"))):
                result["fileReads"].append({"path": fp, "step": si, "turn": st_turn, "tool": tname})
                if fp not in st_rec["readFiles"] and len(st_rec["readFiles"]) < 10:
                    st_rec["readFiles"].append(fp)
                if turn_ref is not None and fp not in turn_ref["fileReads"]:
                    turn_ref["fileReads"].append(fp)
                if tname in ("read_file", "view_file", "view_file_outline", "load_file"):
                    is_skill_flag = bool(unquote_arg(targs.get("IsSkillFile")))
                    if fp.endswith(("/SKILL.md", "\\SKILL.md")) or is_skill_flag:
                        sk_slug = pathlib.Path(fp.replace("\\", "/")).parent.name or pathlib.Path(fp).stem
                        sr = {"path": fp, "slug": sk_slug.lower() if sk_slug else "", "step": si, "tool": tname, "ts": ev_ts, "isSkillFile": is_skill_flag}
                        result["skillReads"].append(sr)
                        if sk_slug and sk_slug not in st_rec["wakes"]:
                            st_rec["wakes"].append(sk_slug)
                        if turn_ref is not None:
                            turn_ref["skillReads"].append(sr)
            elif tname in ("lookup_skills", "get_skill_resources"):
                raw_sk_list = unquote_arg(targs.get("skill_names") or targs.get("skillNames")) if tname == "lookup_skills" else [_as_str(targs.get("name") or targs.get("skill_name"))]
                sk_items = raw_sk_list if isinstance(raw_sk_list, list) else ([raw_sk_list] if isinstance(raw_sk_list, str) else [])
                for r_sk in sk_items:
                    s_sk = str(r_sk or "").strip()
                    if not s_sk:
                        continue
                    sk_pref = s_sk.split(":", 1)[0].strip().lower() if ":" in s_sk else ""
                    clean_sk = s_sk.split(":", 1)[1].strip() if ":" in s_sk else s_sk
                    if not clean_sk:
                        continue
                    sr_path = f"builtin://{clean_sk}/SKILL.md" if sk_pref == "system" else f"{clean_sk}/SKILL.md"
                    sr_l = {"path": sr_path, "slug": clean_sk.lower(), "prefix": sk_pref, "step": si, "tool": tname, "ts": ev_ts}
                    result["skillReads"].append(sr_l)
                    if clean_sk not in st_rec["wakes"]:
                        st_rec["wakes"].append(clean_sk)
                    if turn_ref is not None:
                        turn_ref["skillReads"].append(sr_l)
            elif tname == "swarm":
                result["hasSwarmTool"] = True
                act = _as_str(targs.get("action")).lower()
                if act == "title" and (st_t := _as_str(targs.get("title"))):
                    result["swarmTitle"] = st_t
                elif act == "add":
                    wn, wb, wm = _as_str(targs.get("name")), _as_str(targs.get("brief")), _as_str(targs.get("model")) or last_model
                    tv, nv = unquote_arg(targs.get("tasks")), unquote_arg(targs.get("n"))
                    names = [f"{wn}-{i}" for i in range(1, len(tv) + 1)] if isinstance(tv, list) and tv else ([f"{wn}-{i}" for i in range(1, nv + 1)] if isinstance(nv, int) and nv > 1 else ([wn] if wn else []))
                    for sn in names:
                        if turn_ref is not None:
                            turn_ref["spawnedWorkers"].add(sn.lower())
                        result["swarmWorkers"][sn] = {"name": sn, "brief": wb, "model": wm, "status": "Dispatched"}
                        if not is_child:
                            fl = wb.splitlines()[0] if wb else f"Dispatched worker @{sn}"
                            _add_post(f"post-swarm-add-{si}", f"@{sn}", "Dispatch", created_at, fl[:96], wb[:800] or fl)
                elif act == "model":
                    wn, wm = _as_str(targs.get("name")) or "coordinator", _as_str(targs.get("model"))
                    if wn in result["swarmWorkers"] and wm:
                        result["swarmWorkers"][wn]["model"] = wm
                    _add_post(f"post-swarm-model-{si}", f"@{wn}", "Model Switch", created_at, f"Switched model to {wm or 'default'}", f"Worker @{wn} switched model to {wm or 'default'}")
                elif act == "kill" and (wn := _as_str(targs.get("name"))):
                    if wn in result["swarmWorkers"]:
                        result["swarmWorkers"][wn]["status"] = "Recycled"
                    _add_post(f"post-swarm-kill-{si}", f"@{wn}", "Recycle", created_at, f"Finished and recycled @{wn}", f"Swarm worker @{wn} finished and recycled")
            elif tname == "post_message" and (txt := _as_str(targs.get("text"))):
                ma = _MENTION_RE.match(txt.strip())
                tag = "Done" if "[done]" in txt.lower() else ("Blocked" if "[blocked]" in txt.lower() else "Board Post")
                _add_post(f"post-msg-{slugify_id(actor_handle)}-{si}", f"@{ma.group(1)}" if ma else "@all", tag, created_at, txt.strip().splitlines()[0][:100], txt[:1200])
            elif tname == "invoke_subagent":
                if isinstance(sl := unquote_arg(targs.get("Subagents")), list) and sl:
                    for sa in sl:
                        if isinstance(sa, dict):
                            p_s = str(sa.get("Prompt") or sa.get("Task") or "")
                            result["subagents"].append({"handle": f"@{sa.get('Role') or sa.get('TypeName') or sa.get('Name') or 'subagent'}", "role": "Parallel Subagent", "model": last_model or "Antigravity Agent", "status": "Completed", "brief": p_s[:120], "detail": p_s[:500]})
                else:
                    role = _as_str(targs.get("Name")) or _as_str(targs.get("SubagentName")) or _as_str(targs.get("Role")) or "subagent"
                    p_s = _as_str(targs.get("Task") or targs.get("Prompt") or targs.get("Input"))
                    result["subagents"].append({"handle": f"@{role}", "role": "Subagent", "model": last_model or "Antigravity Agent", "status": "Completed", "brief": p_s[:120], "detail": p_s[:500]})
                    _add_post(f"post-subagent-{si}", f"@{role}", "Subagent", created_at, (p_s.splitlines()[0] if p_s else f"Invoked subagent @{role}")[:96], p_s[:600] or f"Invoked subagent @{role}")
            elif tname == "send_message":
                recip, msg = _as_str(targs.get("Recipient") or targs.get("To") or targs.get("ConversationId")), _as_str(targs.get("Message") or targs.get("Text"))
                if recip or msg:
                    _add_post(f"post-send-{si}", recip if recip.startswith("@") else (f"@{recip}" if recip else "@agent"), "Message", created_at, (msg.splitlines()[0] if msg else "Sent peer message")[:96], msg[:1000])

        if ev_type == "PLANNER_RESPONSE" and not calls:
            if not st_rec["stepKind"]:
                st_rec["stepKind"] = "reply"
            if not st_rec["preview"]:
                rep_raw = ev.get("content") or ev.get("response") or ev.get("text") or ev.get("thought") or ""
                st_rec["preview"] = _clean_step_preview(rep_raw)

        ex_raw = ev.get("exit_code")
        parsed_exit = ex_raw if (isinstance(ex_raw, int) and not isinstance(ex_raw, bool)) else (int(me.group(1)) if (ev_content and (me := _EXIT_CODE_RE.search(ev_content))) else None)
        if parsed_exit is None and (ev_type == "ERROR_MESSAGE" or ev_status == "ERROR") and _is_upstream_transport_error(ev_content):
            result["upstreamRetries"] = int(result.get("upstreamRetries") or 0) + 1
            continue
        is_sys = ev_type == "SYSTEM_MESSAGE" or (ev_type == "USER_INPUT" and "<SYSTEM_MESSAGE>" in ev_content and "<USER_REQUEST>" not in ev_content)
        low_evc = ev_content.lower()
        if is_sys and any(tok in low_evc for tok in ("user_take_over", "tcc_prompt_blocking", "waiting for user approval", "requires user confirmation")):
            _rec_perm("approval", _clean_step_preview(ev_content, 120) or "User confirmation required")
        is_bg_exit = is_sys and ("command exited with code" in low_evc or bool(_match_bg_quoted_cmd(ev_content)))
        meta_cmd = _extract_command_from_event_meta(ev)
        matched_cmd = None
        if is_bg_exit:
            ext_bg = _extract_bg_command_from_system_msg(ev_content)
            if meta_cmd or ext_bg != "background task":
                cmd_s = meta_cmd or ext_bg
            elif pending_cmds:
                matched_cmd = pending_cmds.popleft()
                cmd_s = str(matched_cmd.get("cmd") or "").strip()
            else:
                cmd_s = ""
            t_ev = str(ev.get("tool") or (matched_cmd.get("tool") if matched_cmd else "") or "run_command")
        elif parsed_exit is not None or ev_type == "ERROR_MESSAGE" or ev_status == "ERROR":
            if parsed_exit is not None or ev_type == "GENERIC":
                matched_cmd = pending_cmds.popleft() if pending_cmds else (last_tc if last_tc is not None else None)
                if matched_cmd is last_tc:
                    last_tc = None
            else:
                matched_cmd = last_tc if last_tc is not None else (pending_cmds.popleft() if pending_cmds else None)
                if matched_cmd is last_tc:
                    last_tc = None
            cmd_s = str(meta_cmd or (matched_cmd.get("cmd") if matched_cmd else "") or "").strip()
            t_ev = str(ev.get("tool") or (matched_cmd.get("tool") if matched_cmd else "") or "")
        elif ev_type == "GENERIC" and not calls:
            matched_cmd = last_tc if last_tc is not None else None
            if matched_cmd is last_tc:
                last_tc = None
            cmd_s = str(meta_cmd or (matched_cmd.get("cmd") if matched_cmd else "") or "").strip()
            t_ev = str(ev.get("tool") or (matched_cmd.get("tool") if matched_cmd else "") or "")
        else:
            cmd_s, t_ev = meta_cmd, str(ev.get("tool") or "")

        cmd_rec = bool((cmd_s and cmd_s != "background task") or (t_ev and t_ev != "run_command"))
        if not cmd_rec and (parsed_exit is not None or is_bg_exit):
            cmd_s = "background task"
        if cmd_rec and cmd_s:
            cmd_s_trunc = bool(len(cmd_s) > 8192 or ev.get("_approx_tool_calls"))
            cmd_for_risk = cmd_s[:MAX_TRANSCRIPT_LINE_BYTES]
            if not any(isinstance(x, dict) and x.get("cmd") == cmd_for_risk for x in st_rec["allCmds"]):
                st_rec["allCmds"].append({"cmd": cmd_for_risk, "truncated": cmd_s_trunc})
            if not st_rec.get("fullCmd") or len(cmd_s) >= len(str(st_rec.get("fullCmd") or "")):
                st_rec["fullCmd"] = cmd_for_risk
                st_rec["cmdTruncated"] = bool(st_rec.get("cmdTruncated")) or cmd_s_trunc
            st_rec["lastCmd"] = _scrub_display_prefix(cmd_s, 120)
        if parsed_exit is not None and st_rec["exitCode"] is None:
            st_rec["exitCode"] = parsed_exit
        if t_ev and not st_rec["lastTool"]:
            st_rec["lastTool"] = t_ev

        if not calls:
            out_txt_raw = ev_content or _as_str(ev.get("output"))
            if parsed_exit is not None:
                if not st_rec["stepKind"]:
                    st_rec["stepKind"] = "cmd_result"
                if not st_rec["preview"] and out_txt_raw:
                    st_rec["preview"] = _clean_step_preview(out_txt_raw)
            elif ev_type == "GENERIC":
                if not st_rec["stepKind"]:
                    st_rec["stepKind"] = "tool_result"
                if not st_rec["preview"] and out_txt_raw:
                    st_rec["preview"] = _clean_step_preview(out_txt_raw)
            elif is_sys and not st_rec["stepKind"]:
                st_rec["stepKind"] = "system"
                if not st_rec["preview"]:
                    st_rec["preview"] = "Connected local folders" if new_conn_folders else _clean_step_preview(ev_content)

        step_ev = si if valid_si else 0
        ev_turn = cur_turn["turnIndex"] if cur_turn is not None else max(1, len(result["rawTurns"]))
        if parsed_exit == 0:
            if (sig := _norm_cmd_sig(cmd_s if cmd_rec else "", "")):
                result["cmdEvents"].append({"kind": "command_ok", "sig": sig, "cmd": cmd_s if cmd_rec else "", "turn": ev_turn, "step": step_ev, "summary": ""})
        elif (parsed_exit is not None or ev_type == "ERROR_MESSAGE" or ev_status == "ERROR") and not _is_transcript_noise_failure(ev_content, t_ev, cmd_s):
            is_exit_fail = parsed_exit is not None
            dcat = _classify_command_diagnostic(cmd_s if cmd_rec else "", ev_content, parsed_exit, t_ev)
            sex = _extract_stderr_excerpt(ev_content, ev.get("output"))
            esum = scrub_sensitive_text(_extract_err_summary(ev_content, cmd=cmd_s if cmd_rec else "", exit_code=parsed_exit, output_obj=ev.get("output")))
            if dcat == "permission" or "policy_decision_deny" in low_evc:
                _rec_perm("blocked", esum or cmd_s or t_ev or "Permission denied")
            sig = _norm_cmd_sig(cmd_s if cmd_rec else "", esum) or (f"exit-{parsed_exit}" if is_exit_fail else "error")
            kind = "command_fail" if is_exit_fail else "error"
            rec_cmd = (cmd_s if cmd_rec else "background task") if is_exit_fail else (cmd_s if cmd_rec else "")
            result["cmdEvents"].append({"kind": kind, "sig": sig, "cmd": rec_cmd, "cmdRecorded": cmd_rec, "tool": t_ev, "exitCode": parsed_exit, "stderrExcerpt": sex, "category": dcat, "turn": ev_turn, "step": step_ev, "summary": esum})
            pf = st_rec["fail"]
            pcat = str(pf.get("category") or "error") if isinstance(pf, dict) else "none"
            if pf is None or (_DIAG_PRIORITY.get(dcat, 0) >= _DIAG_PRIORITY.get(pcat, 0) if is_exit_fail else _DIAG_PRIORITY.get(dcat, 0) > _DIAG_PRIORITY.get(pcat, 0)):
                eff_fail_cmd = (cmd_s or "background task") if is_exit_fail else cmd_s
                st_rec["fail"] = {"kind": kind, "exitCode": parsed_exit, "cmd": eff_fail_cmd, "fullCmd": eff_fail_cmd[:MAX_TRANSCRIPT_LINE_BYTES] if eff_fail_cmd else "", "cmdTruncated": len(eff_fail_cmd) > 8192 if eff_fail_cmd else False, "cmdRecorded": cmd_rec, "tool": t_ev, "summary": esum, "stderrExcerpt": sex, "category": dcat, "sig": sig, "turn": ev_turn}
            if cur_turn is not None and dcat != "benign":
                cur_turn["errorCount"] += 1
                if len(cur_turn["errorSummaries"]) < 3 and esum not in cur_turn["errorSummaries"]:
                    cur_turn["errorSummaries"].append(esum)

    result["compactions"] = compactions.report(partial=had_parse_error)
    result["stepSamples"] = [step_map[k] for k in sorted(step_map)]
    if can_cache:
        with _STORE_CACHE_LOCK:
            if len(_PARSED_TRANSCRIPT_CACHE) >= _MAX_TRANSCRIPT_CACHE:
                for ok in list(_PARSED_TRANSCRIPT_CACHE)[: _MAX_TRANSCRIPT_CACHE // 4]:
                    _PARSED_TRANSCRIPT_CACHE.pop(ok, None)
            _PARSED_TRANSCRIPT_CACHE[t_key] = (t_sig, result)
        if eff_cache_home is not None:
            parse_cache_put(eff_cache_home, disk_ns, disk_ver, disk_key, disk_stat_sig, _serialize_transcript_full(result))
    return result


def _build_human_outcome(status: str, anomaly_severity: str, *, last_turn_has_error: bool = False, issue_category: Optional[str] = None) -> Dict[str, Any]:
    if status == "running":
        return {"kind": "running", "label": "Running"}
    if status == "unknown":
        return {"kind": "unknown", "label": "Unverified"}
    if issue_category is not None:
        return {"error": {"kind": "error", "label": "Ended with error"}, "timeout": {"kind": "timed_out", "label": "Timed out"}, "permission": {"kind": "blocked", "label": "Blocked by rule"}}.get(issue_category.strip().lower(), {"kind": "idle", "label": "Completed"})
    return {"kind": "error", "label": "Ended with error"} if (anomaly_severity == "danger" or last_turn_has_error) else {"kind": "idle", "label": "Completed"}


def _apply_session_outcome(
    target: Dict[str, Any],
    *,
    last_turn_err: bool,
    unres_cat: str,
) -> None:
    if target.get("sessionKind") == "bounty_exec":
        target["outcome"] = {"kind": "unlinked", "label": "Unlinked"}
    else:
        target["outcome"] = _build_human_outcome(
            str(target.get("status") or "idle"),
            str(target.get("anomalySeverity") or "none"),
            last_turn_has_error=last_turn_err,
            issue_category=unres_cat,
        )


def _group_root_children(rows_by_id: Mapping[str, Dict[str, Any]]) -> Tuple[Set[str], Dict[str, List[Dict[str, Any]]]]:
    roots, children = set(), {}
    for cid, row in rows_by_id.items():
        pid = row["parent_conversation_id"]
        if not pid or pid not in rows_by_id:
            roots.add(cid)
            continue
        cur, visited = pid, {cid}
        while cur in rows_by_id and cur not in visited:
            visited.add(cur)
            nxt = rows_by_id[cur]["parent_conversation_id"]
            if not nxt or nxt not in rows_by_id:
                break
            cur = nxt
        roots.add(cur)
        children.setdefault(cur, []).append(row)
    return roots, children


_VALID_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,180}$")


def is_valid_session_id(session_id: Any) -> bool:
    """Canonical session ID validator rejecting path traversal, slashes, globs, and control chars."""
    if not isinstance(session_id, str):
        return False
    s = session_id.strip()
    if not s or not _VALID_SESSION_ID_RE.fullmatch(s):
        return False
    if ".." in s or s.startswith("."):
        return False
    return True


class SessionStore:
    def __init__(self, home_dir: Optional[pathlib.Path] = None, code_root: Optional[pathlib.Path] = None, global_agents_dir: Optional[pathlib.Path] = None, gemini_dir: Optional[pathlib.Path] = None) -> None:
        self.home_dir = (home_dir or pathlib.Path.home()).expanduser()
        self._code_root_override: Optional[pathlib.Path] = code_root
        self._code_root_resolved: Optional[pathlib.Path] = None
        self.global_agents_dir = (global_agents_dir or (self.home_dir / ".agents")).expanduser()
        self.gemini_dir = (gemini_dir or (self.home_dir / ".gemini")).expanduser()

    @property
    def code_root(self) -> pathlib.Path:
        if self._code_root_resolved is None:
            self._code_root_resolved = _lazy_load_settings(
                home_dir=self.home_dir,
                cli_overrides={"code_root": self._code_root_override} if self._code_root_override is not None else None,
            ).code_root
        return self._code_root_resolved

    @code_root.setter
    def code_root(self, value: pathlib.Path) -> None:
        self._code_root_resolved = value

    def _discover_brain_roots(self) -> List[Tuple[str, pathlib.Path]]:
        return [(sub, br) for sub in APP_SUBDIRS if _safe_is_dir(br := self.gemini_dir / sub / "brain")]

    def _find_brain_dir(self, conv_id: str, preferred_app: str = "") -> Optional[pathlib.Path]:
        if not is_valid_session_id(conv_id):
            return None
        gem_str = str(self.gemini_dir)
        order = (preferred_app, *(s for s in APP_SUBDIRS if s != preferred_app)) if preferred_app in APP_SUBDIRS else APP_SUBDIRS
        for sub in order:
            brain_root_str = os.path.join(gem_str, sub, "brain")
            cand_str = os.path.join(brain_root_str, conv_id)
            try:
                lst = os.lstat(cand_str)
            except OSError:
                continue
            if stat.S_ISDIR(lst.st_mode):
                # conv_id is validated (no slashes or '..') and cand is a direct non-symlink directory
                return pathlib.Path(cand_str)
            if not stat.S_ISLNK(lst.st_mode):
                continue
            if not os.path.isdir(brain_root_str) or not os.path.isdir(cand_str):
                continue
            try:
                root_real = os.path.realpath(brain_root_str).rstrip(os.sep)
                cand_real = os.path.realpath(cand_str).rstrip(os.sep)
                if os.path.dirname(cand_real) == root_real and cand_real.startswith(root_real + os.sep):
                    return pathlib.Path(cand_str)
            except OSError:
                continue
        return None

    def _safe_transcript_path(self, sdir: Optional[pathlib.Path]) -> Optional[pathlib.Path]:
        if sdir is None:
            return None
        tp = sdir / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            sdir_real = os.path.realpath(str(sdir)).rstrip(os.sep)
            tp_real = os.path.realpath(str(tp))
            if not tp_real.startswith(sdir_real + os.sep):
                return None
            return tp if tp.is_file() else None
        except OSError:
            return None

    def _db_wal_sigs(self) -> Tuple[Tuple[int, ...], ...]:
        gem_s = str(self.gemini_dir)
        out_s: List[Tuple[int, ...]] = []
        for sub in APP_SUBDIRS:
            db_s = os.path.join(gem_s, sub, "conversation_summaries.db")
            out_s.append((*_fast_stat_sig_str(db_s), *_fast_stat_sig_str(db_s + "-wal")))
        return tuple(out_s)

    def _query_db_rows(self, *, _had_err_out: Optional[List[bool]] = None) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
        gkey, csigs = str(self.gemini_dir), self._db_wal_sigs()
        has_stat_err = any(v == -1 for row_s in csigs for v in row_s)
        if not has_stat_err:
            with _STORE_CACHE_LOCK:
                if (hit := _DB_ROWS_CACHE.get(gkey)) is not None and hit[0] == csigs:
                    return hit[1], {cid: dict(r) for cid, r in hit[2].items()}

        eff_cache_home = (
            self.home_dir
            if _safe_is_dir(self.home_dir / ".agent-lens")
            else (pathlib.Path.home() if is_path_under_home(self.gemini_dir) else None)
        )
        if eff_cache_home is not None and not has_stat_err:
            disk_hit = parse_cache_get(eff_cache_home, "db_rows_v1", _DB_ROWS_VERSION, gkey, csigs)
            if isinstance(disk_hit, dict) and isinstance(disk_hit.get("rows"), dict) and isinstance(disk_hit.get("dbConnected"), bool):
                db_c_h = bool(disk_hit["dbConnected"])
                rows_h = {str(cid): dict(r) for cid, r in disk_hit["rows"].items() if isinstance(r, dict)}
                with _STORE_CACHE_LOCK:
                    if len(_DB_ROWS_CACHE) >= 32:
                        _DB_ROWS_CACHE.clear()
                    _DB_ROWS_CACHE[gkey] = (csigs, db_c_h, {cid: dict(r) for cid, r in rows_h.items()})
                return db_c_h, rows_h

        def _merge(ex: Optional[Dict[str, Any]], inc: Dict[str, Any]) -> Dict[str, Any]:
            if ex is None:
                return dict(inc)
            incoming = report_rank(inc["mtime"], inc["killed"], running_flag(inc["status"]))
            previous = report_rank(ex["mtime"], ex["killed"], running_flag(ex["status"]))
            p, s = (dict(inc), ex) if incoming >= previous else (dict(ex), inc)
            p["workspace_uris"] = list(dict.fromkeys([*(p.get("workspace_uris") or ()), *(s.get("workspace_uris") or ())]))
            p["tags"] = list(dict.fromkeys([*(p.get("tags") or ()), *(s.get("tags") or ())]))
            for k in ("title", "preview", "parent_conversation_id", "project_id", "agent_name"):
                p[k] = p.get(k) or s.get(k) or ""
            p["step_count"] = max(int(p.get("step_count") or 0), int(s.get("step_count") or 0))
            p["is_swarm_worker"] = bool(p.get("is_swarm_worker") or s.get("is_swarm_worker"))
            return p

        wanted = ("conversation_id", "title", "preview", "step_count", "last_modified_time", "workspace_uris", "status", "source", "project_id", "agent_name", "parent_conversation_id", "nesting_depth", "killed", "app_data_dir", "tags")
        db_conn, had_err, rows_by_id = False, False, {}
        for sub in APP_SUBDIRS:
            dbp = self.gemini_dir / sub / "conversation_summaries.db"
            if not _safe_is_file(dbp):
                continue
            fcols, frows = None, None
            has_wal = os.path.exists(str(dbp) + "-wal")
            sfx_order = ("mode=ro", "mode=ro&immutable=1") if has_wal else ("mode=ro&immutable=1", "mode=ro")
            has_raw_col = False
            for sfx in sfx_order:
                con: Optional[sqlite3.Connection] = None
                try:
                    con = sqlite3.connect(f"file:{dbp}?{sfx}", uri=True, timeout=5.0)
                    if "immutable=1" not in sfx:
                        con.execute("PRAGMA busy_timeout=5000;")
                    ex_cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                    if "conversation_id" not in ex_cols:
                        fcols, frows = [], []
                        break
                    fcols = [c for c in wanted if c in ex_cols]
                    has_raw_col = "raw_summary" in ex_cols
                    select_exprs = list(fcols)
                    if has_raw_col:
                        select_exprs.append("CASE WHEN instr(raw_summary, CAST('bounty:' AS BLOB)) > 0 THEN raw_summary ELSE NULL END")
                        select_exprs.append("CASE WHEN instr(raw_summary, CAST('Swarm Worker' AS BLOB)) > 0 THEN 1 ELSE 0 END")
                    frows = con.execute("SELECT " + ", ".join(select_exprs) + " FROM conversation_summaries").fetchall()
                    break
                except (sqlite3.Error, OSError):
                    fcols = frows = None
                finally:
                    if con is not None:
                        try:
                            con.close()
                        except sqlite3.Error:
                            con = None
            if fcols is None or frows is None:
                had_err = True
                with _STORE_CACHE_LOCK:
                    fb = [dict(r) for r in _LAST_GOOD_DB_ROWS_BY_PATH.get(str(dbp), [])]
                if fb:
                    db_conn = True
                    for r in fb:
                        rows_by_id[r["conversation_id"]] = _merge(rows_by_id.get(r["conversation_id"]), r)
                continue
            if not fcols:
                continue
            db_conn, norm_list = True, []
            n_fcols = len(fcols)
            for rr in frows:
                rec = dict(zip(fcols, rr[:n_fcols]))
                if not (cid := str(rec.get("conversation_id") or "").strip()):
                    continue
                rb = rr[n_fcols] if has_raw_col else None
                is_sw_worker = bool(rr[n_fcols + 1]) if has_raw_col else False
                tags = _extract_tags_list(rec.get("tags"))
                if isinstance(rb, (bytes, bytearray)):
                    for rbid in _BOUNTY_RAW_TAG_BYTES_RE.findall(rb):
                        if (ts := "bounty:" + rbid.decode("utf-8", errors="ignore")) not in tags:
                            tags.append(ts)
                norm = {
                    "conversation_id": cid, "title": str(rec.get("title") or "").strip(), "preview": str(rec.get("preview") or "").strip(),
                    "step_count": int(rec.get("step_count") or 0), "mtime": parse_iso_timestamp(rec.get("last_modified_time")) or 0.0,
                    "workspace_uris": _parse_workspace_uris(rec.get("workspace_uris")), "tags": tags, "status": str(rec.get("status") or ""),
                    "project_id": str(rec.get("project_id") or ""), "agent_name": str(rec.get("agent_name") or "").strip(),
                    "parent_conversation_id": str(rec.get("parent_conversation_id") or "").strip(), "nesting_depth": int(rec.get("nesting_depth") or 0),
                    "killed": bool(rec.get("killed") or False), "source_app": str(rec.get("app_data_dir") or sub),
                    "is_swarm_worker": is_sw_worker, "from_db": True,
                }
                norm_list.append(dict(norm))
                rows_by_id[cid] = _merge(rows_by_id.get(cid), norm)
            with _STORE_CACHE_LOCK:
                _LAST_GOOD_DB_ROWS_BY_PATH[str(dbp)] = norm_list
        if had_err or has_stat_err:
            if _had_err_out is not None:
                _had_err_out.append(True)
        else:
            with _STORE_CACHE_LOCK:
                if len(_DB_ROWS_CACHE) >= 32:
                    _DB_ROWS_CACHE.clear()
                _DB_ROWS_CACHE[gkey] = (csigs, db_conn, {cid: dict(r) for cid, r in rows_by_id.items()})
            if eff_cache_home is not None:
                parse_cache_put(eff_cache_home, "db_rows_v1", _DB_ROWS_VERSION, gkey, csigs, {"dbConnected": db_conn, "rows": rows_by_id})
        return db_conn, rows_by_id

    def _scan_fs_brain_rows(self, existing_ids: Set[str], brain_roots: Sequence[Tuple[str, pathlib.Path]], *, _had_err_out: Optional[List[bool]] = None) -> Dict[str, Dict[str, Any]]:
        extra: Dict[str, Dict[str, Any]] = {}
        for sub, br in brain_roots:
            try:
                it = os.scandir(str(br))
            except OSError:
                if _had_err_out is not None:
                    _had_err_out.append(True)
                continue
            with it:
                for entry in it:
                    ename = entry.name
                    if ename.startswith(".") or ename in existing_ids or ename in extra:
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=True):
                            continue
                        sst = os.stat(entry.path)
                    except OSError:
                        if _had_err_out is not None:
                            _had_err_out.append(True)
                        continue
                    dir_read = 1 if os.access(entry.path, os.R_OK) else 0
                    if not dir_read:
                        if _had_err_out is not None:
                            _had_err_out.append(True)
                        continue
                    sdir = pathlib.Path(entry.path)
                    tp = sdir / ".system_generated" / "logs" / "transcript.jsonl"
                    tsig = _fast_stat_sig(tp)
                    wsig = _fast_stat_sig(sdir / "walkthrough.md")
                    ipsig = _fast_stat_sig(sdir / "implementation_plan.md")
                    tmsig = _fast_stat_sig(sdir / "task.md")
                    sig_has_err = any(
                        s == _ERR_STAT or (s != _MISSING_STAT and s[3] == 0)
                        for s in (tsig, wsig, ipsig, tmsig)
                    )
                    rsig = (int(sst.st_mtime_ns), int(sst.st_mode), dir_read, tsig, wsig, ipsig, tmsig)
                    rkey = (sub, entry.path)
                    if not sig_has_err:
                        with _STORE_CACHE_LOCK:
                            hit = _FS_BRAIN_ROW_CACHE.get(rkey)
                        if hit is not None and hit[0] == rsig:
                            if hit[1] is not None:
                                extra[ename] = dict(hit[1])
                            continue
                    h1 = _first_md_h1(sdir)
                    if not h1 and tsig == _MISSING_STAT:
                        if not sig_has_err:
                            with _STORE_CACHE_LOCK:
                                if len(_FS_BRAIN_ROW_CACHE) >= _MAX_BRAIN_CACHE:
                                    _FS_BRAIN_ROW_CACHE.clear()
                                _FS_BRAIN_ROW_CACHE[rkey] = (rsig, None)
                        elif _had_err_out is not None:
                            _had_err_out.append(True)
                        continue
                    tp_diag: List[str] = []
                    p = parse_transcript_file(tp, cache_home=self.home_dir, _diag_out=tp_diag) if tsig != _MISSING_STAT else None
                    title = h1 or ((p["swarmTitle"] or p["firstUserInput"]) if p else "")
                    fin = p["firstUserInput"] if p else ""
                    built = {
                        "conversation_id": ename, "title": title, "preview": fin or title, "firstUserInput": fin,
                        "step_count": p["stepCount"] if p else 0, "mtime": sst.st_mtime, "workspace_uris": list(p["workspaceHints"]) if p else [],
                        "status": "CASCADE_RUN_STATUS_IDLE", "project_id": "", "agent_name": "", "parent_conversation_id": "",
                        "nesting_depth": 0, "killed": False, "source_app": sub, "is_swarm_worker": False, "from_db": False,
                        "fs_has_swarm": bool(p and (p["hasSwarmTool"] or p["swarmWorkers"])), "fs_has_subagent": bool(p and p["subagents"]),
                    }
                    if not sig_has_err and not tp_diag:
                        with _STORE_CACHE_LOCK:
                            if len(_FS_BRAIN_ROW_CACHE) >= _MAX_BRAIN_CACHE:
                                _FS_BRAIN_ROW_CACHE.clear()
                            _FS_BRAIN_ROW_CACHE[rkey] = (rsig, dict(built))
                    elif _had_err_out is not None:
                        _had_err_out.append(True)
                    extra[ename] = built
        return extra

    def _build_session_index(self, workspaces: Sequence[WorkspaceNode], include_system: bool = False, *, _had_err_out: Optional[List[bool]] = None) -> Tuple[bool, List[str], List[SessionSummary], Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]], int]:
        broots_p = self._discover_brain_roots()
        db_conn, rows_by_id = self._query_db_rows(_had_err_out=_had_err_out)
        rows_by_id.update(self._scan_fs_brain_rows(set(rows_by_id), broots_p, _had_err_out=_had_err_out))
        root_ids, children_by_root = _group_root_children(rows_by_id)
        ws_by_id, ws_entries = {ws["id"]: ws for ws in workspaces}, _precompute_ws_entries(workspaces)
        for ws in workspaces:
            ws["sessionCount"] = ws["runningSessionCount"] = 0

        all_sum = []
        now_ts = time.time()
        ws_match_memo: Dict[Tuple[str, ...], Tuple[Optional[WorkspaceNode], str, str]] = {}
        ws_all_memo: Dict[Tuple[str, ...], Tuple[List[WorkspaceNode], str, List[str]]] = {}
        for rid in root_ids:
            row = rows_by_id[rid]
            children = sorted(children_by_root.get(rid, []), key=lambda c: (c["mtime"], c["agent_name"]))
            eff_m = max([row["mtime"], *(c["mtime"] for c in children)])
            skind, lcid = classify_session_row(row)
            uk = tuple(row["workspace_uris"])
            if (wm := ws_match_memo.get(uk)) is None:
                wm = _match_workspace(uk, workspaces, _ws_entries=ws_entries)
                ws_match_memo[uk] = wm
            ws_obj, ws_id, ws_lbl = wm
            if (wa := ws_all_memo.get(uk)) is None:
                wa = _match_all_workspaces(uk, workspaces, _ws_entries=ws_entries)
                ws_all_memo[uk] = wa
            m_all, pname, mfolders = wa
            rtitle = row["title"] or (_extract_user_request_full(row["preview"])[0][:80] if row["preview"] else "")
            if not rtitle and (sd := self._find_brain_dir(rid, row["source_app"])) is not None:
                rtitle = _first_md_h1(sd)
            cnames = {c["agent_name"].lower() for c in children if c["agent_name"]}
            if any(c.get("is_swarm_worker") for c in children) or row.get("fs_has_swarm") or "/swarm" in (row["preview"] or "").lower() or "monitor" in cnames or "verifier" in cnames or len(cnames - {"browser", "subagent", "explore", "research"}) >= 2:
                mode, mlbl = "swarm", f"Swarm ({max(2, len(children) + 1)})"
            elif children or row.get("fs_has_subagent"):
                mode, mlbl = "subagent", f"Subagent ({len(children) + 1})"
            else:
                mode, mlbl = "single", "Single"
            standing = mode == "swarm" and bool(children) and any(not c.get("killed") for c in children) and eff_m > 0 and 0.0 <= (now_ts - eff_m) < 1800.0
            state = group_status(row, children, standing)
            is_run = state == "running"
            if ws_obj is not None and ws_id in ws_by_id and skind == "human":
                ws_by_id[ws_id]["sessionCount"] += 1
                ws_by_id[ws_id]["runningSessionCount"] += 1 if is_run else 0
            all_sum.append((eff_m, {
                "id": rid, "workspaceId": ws_id, "workspaceLabel": ws_lbl,
                "workspaceIds": [w["id"] for w in m_all] if m_all else ([ws_id] if ws_id != "unassigned" else []),
                "workspaceLabels": [w["label"] for w in m_all] if m_all else ([ws_lbl] if ws_id != "unassigned" else []),
                "projectName": pname, "mountedFolders": mfolders, "swarmStandingBy": standing,
                "title": (rtitle or f"Session {rid[:8]}")[:72], "mode": mode, "modeLabel": mlbl,
                "status": state, "statusLabel": state.capitalize(),
                "timeAgo": fmt_time_ago(eff_m), "lastModifiedIso": ts_to_iso(eff_m),
                "stepCount": row["step_count"], "childCount": len(children), "sourceApp": row["source_app"],
                "sessionKind": skind, "linkedCardId": lcid, "durationSec": 0.0, "modifiedFileCount": 0, "anomalyCount": 0, "anomalySeverity": "none",
            }))

        hidden = sum(1 for _, s in all_sum if s["sessionKind"] != "human")
        selected = all_sum if include_system else [(t, s) for t, s in all_sum if s["sessionKind"] == "human"]
        selected.sort(key=lambda it: (1 if it[1]["status"] == "running" else 0, it[0]), reverse=True)
        return db_conn, [str(p) for _, p in broots_p], [s for _, s in selected], rows_by_id, children_by_root, hidden

    def _enrich_summary_signals(self, summary: SessionSummary, matched_ws: Optional[WorkspaceNode], global_items: Sequence[GlobalItem], audit_findings: Sequence[Dict[str, Any]], *, workspaces: Sequence[WorkspaceNode] = (), children: Sequence[Mapping[str, Any]] = (), _batch_puts: Optional[List[Tuple[str, Any, Any]]] = None) -> SessionSummary:
        if summary.get("sourceApp") in ("codex", "claude", "pi"):
            return dict(summary)
        sdir = self._find_brain_dir(summary["id"], summary["sourceApp"])
        tp = (sdir / ".system_generated" / "logs" / "transcript.jsonl") if sdir else None
        fp = (sdir / ".system_generated" / "logs" / "transcript_full.jsonl") if sdir else None
        dups, scoped = _find_duplicate_skill_slugs(matched_ws, global_items), _find_workspace_scoped_findings(matched_ws, audit_findings)
        fsig = f"|full={fst[0]}:{fst[1]}:{fst[2]}:{fst[3]}" if (fp is not None and (fst := _fast_stat_sig(fp)) != _MISSING_STAT) else ""
        ch_tps, ch_sigs = [], []
        for ch in children[:MAX_CHILD_TRANSCRIPTS_TO_SCAN]:
            if (cid := str(ch.get("conversation_id") or "")) and (cd := self._find_brain_dir(cid, str(ch.get("source_app") or ""))):
                ctp = cd / ".system_generated" / "logs" / "transcript.jsonl"
                if (cs := _fast_stat_sig(ctp)) not in (_MISSING_STAT, _ERR_STAT) and cs[3] == 1:
                    ch_tps.append((str(ch.get("agent_name") or cid[:8]), ctp))
                    ch_sigs.append(f"{cid}:{cs[0]}:{cs[1]}:{cs[2]}:{cs[3]}")
        ctx_sig = f"{matched_ws['fullPath'] if matched_ws else ''}|dup={','.join(dups)}|aud={','.join(str(f.get('id') or '') for f in scoped)}{fsig}{'|ch=' + ','.join(ch_sigs) if ch_sigs else ''}"

        metrics = None
        rec_ws_tuple: Optional[Tuple[WorkspaceNode, str, str]] = None
        if tp is not None and (tst := _fast_stat_sig(tp)) not in (_MISSING_STAT, _ERR_STAT) and tst[3] == 1:
            cached = _TRANSCRIPT_SIGNAL_CACHE.get(str(tp))
            if cached is not None and cached[:2] == (tst, ctx_sig):
                metrics = cached[2]
                if matched_ws is None and workspaces:
                    c_hints = list(dict.fromkeys([*(metrics.get("workspaceHints") or []), *(metrics.get("toolPathHints") or [])]))
                    if c_hints:
                        rws, rwid, rwlbl = _match_workspace(c_hints, workspaces)
                        if rws is not None:
                            rec_ws_tuple = (rws, rwid, rwlbl)
                            if _find_duplicate_skill_slugs(rws, global_items) or _find_workspace_scoped_findings(rws, audit_findings):
                                metrics = None
            if metrics is None:
                sig_diag: List[str] = []
                parsed = parse_transcript_file(tp, is_child=False, summary_only=True, cache_home=self.home_dir, _batch_puts=_batch_puts, _diag_out=sig_diag)
                eff_ws = matched_ws
                if eff_ws is None and workspaces:
                    p_hints = list(dict.fromkeys([*(parsed.get("workspaceHints") or []), *(parsed.get("toolPathHints") or [])]))
                    if p_hints:
                        rws, rwid, rwlbl = _match_workspace(p_hints, workspaces)
                        if rws is not None:
                            eff_ws = rws
                            rec_ws_tuple = (rws, rwid, rwlbl)
                chw, chc = [], []
                for cn, ctp in ch_tps:
                    cp = parse_transcript_file(ctp, actor_handle=f"@{cn}", is_child=True, summary_only=True, cache_home=self.home_dir, _batch_puts=_batch_puts, _diag_out=sig_diag)
                    chw.extend(cp.get("repoWrites") or [])
                    chc.extend(cp.get("cmdEvents") or [])
                dist = _distill_session_signals(parsed, eff_ws, self.home_dir, extra_repo_writes=chw, extra_cmd_events=chc, global_items=global_items, audit_findings=audit_findings)
                rt = parsed.get("rawTurns") or []
                metrics = {
                    "durationSec": dist["durationSec"], "modifiedFileCount": dist["modifiedFileCount"],
                    "anomalyCount": dist["anomalyCount"], "anomalySeverity": dist["anomalySeverity"],
                    "issueCategory": dist["issueCategory"], "issueCounts": dict(dist["issueCounts"]),
                    "unresolvedCategory": dist["unresolvedCategory"], "approx": bool(parsed.get("approx")),
                    "firstTs": parsed.get("firstTs"), "workspaceHints": list(parsed.get("workspaceHints") or []),
                    "toolPathHints": list(parsed.get("toolPathHints") or []),
                    "lastTurnErr": bool(rt and int((dist.get("turnUnresolvedErrorCounts") or {}).get(len(rt), 0)) > 0),
                }
                if not sig_diag:
                    _TRANSCRIPT_SIGNAL_CACHE[str(tp)] = (tst, ctx_sig, metrics)

        if metrics is None:
            wc = len(dups) + len(scoped)
            metrics = {"durationSec": 0.0, "modifiedFileCount": 0, "anomalyCount": wc, "anomalySeverity": "warn" if wc > 0 else "none", "issueCategory": "none", "issueCounts": {"error": 0, "timeout": 0, "permission": 0, "benign": 0}, "unresolvedCategory": "none", "approx": False, "firstTs": None, "workspaceHints": [], "toolPathHints": [], "lastTurnErr": False}

        enr = {**summary, "durationSec": metrics["durationSec"], "modifiedFileCount": metrics["modifiedFileCount"], "anomalyCount": metrics["anomalyCount"], "anomalySeverity": metrics["anomalySeverity"], "issueCategory": metrics["issueCategory"], "issueCounts": dict(metrics["issueCounts"]), **({"approx": True} if metrics.get("approx") else {})}
        ws_hints = [h for h in metrics["workspaceHints"] if isinstance(h, str) and h]
        rec_hints = list(dict.fromkeys([*ws_hints, *(h for h in metrics["toolPathHints"] if isinstance(h, str) and h)]))
        if matched_ws is None and workspaces:
            if rec_ws_tuple is None and rec_hints:
                rws, rwid, rwlbl = _match_workspace(rec_hints, workspaces)
                if rws is not None:
                    rec_ws_tuple = (rws, rwid, rwlbl)
            if rec_ws_tuple is not None:
                rws, rwid, rwlbl = rec_ws_tuple
                matched_ws, enr["workspaceId"], enr["workspaceLabel"] = rws, rwid, rwlbl
                if enr.get("sessionKind") == "human":
                    rws["sessionCount"] = int(rws.get("sessionCount") or 0) + 1
                    rws["runningSessionCount"] = int(rws.get("runningSessionCount") or 0) + (1 if enr.get("status") == "running" else 0)
        if not enr.get("linkedCardId"):
            for h in ws_hints:
                if (mw := _CONTROL_PLANE_WORKTREE_URI_RE.search(h.replace("\\", "/"))):
                    enr["linkedCardId"] = mw.group(1)
                    break
        _apply_session_outcome(enr, last_turn_err=bool(metrics["lastTurnErr"]), unres_cat=str(metrics["unresolvedCategory"]))
        return enr

    def _verify_fs_extra_sigs(
        self,
        fs_extra_sigs: Sequence[Tuple[str, int, int, int, Tuple[int, int, int, int], Tuple[int, int, int, int], Tuple[int, int, int, int], Tuple[int, int, int, int]]],
    ) -> bool:
        for dpath, dmtime, dmode, dread, tp_s, w_s, ip_s, tm_s in fs_extra_sigs:
            if dread != 1:
                return False
            try:
                st = os.stat(dpath)
                if int(st.st_mtime_ns) != dmtime or int(st.st_mode) != dmode or not os.access(dpath, os.R_OK):
                    return False
            except OSError:
                return False
            sd = pathlib.Path(dpath)
            if (
                _fast_stat_sig(sd / ".system_generated" / "logs" / "transcript.jsonl") != tp_s
                or _fast_stat_sig(sd / "walkthrough.md") != w_s
                or _fast_stat_sig(sd / "implementation_plan.md") != ip_s
                or _fast_stat_sig(sd / "task.md") != tm_s
            ):
                return False
        return True

    def get_health(self) -> Dict[str, Any]:
        broots_p = self._discover_brain_roots()
        db_sigs = self._db_wal_sigs()
        br_dir_sigs = tuple((sub, _fast_stat_sig(self.gemini_dir / sub / "brain")) for sub in APP_SUBDIRS)
        base_sig = (db_sigs, br_dir_sigs)
        gkey = str(self.gemini_dir)
        sig_has_err = (
            any(v == -1 for row_s in db_sigs for v in row_s)
            or any(s == _ERR_STAT or (s != _MISSING_STAT and s[3] == 0) for _, s in br_dir_sigs)
        )

        if not sig_has_err:
            with _STORE_CACHE_LOCK:
                mem_hit = _HEALTH_CACHE.get(gkey)
            if mem_hit is not None and mem_hit[0] == base_sig and self._verify_fs_extra_sigs(mem_hit[1]):
                db_conn, br_cnt, sess_cnt = mem_hit[2]
                return {
                    "ok": True,
                    "schemaVersion": SCHEMA_VERSION,
                    "scannedAt": now_scanned_at(),
                    "dbConnected": db_conn,
                    "brainRootCount": br_cnt,
                    "sessionCount": sess_cnt,
                }

        eff_cache_home = self.home_dir if _safe_is_dir(self.home_dir / ".agent-lens") else (pathlib.Path.home() if is_path_under_home(self.gemini_dir) else None)
        if eff_cache_home is not None and not sig_has_err:
            disk_hit = parse_cache_get(eff_cache_home, "health_v1", "v2", gkey, base_sig)
            if isinstance(disk_hit, dict):
                try:
                    raw_extra = disk_hit.get("fsExtraSigs") or ()
                    extra_sigs = tuple(
                        (
                            str(e[0]),
                            int(e[1]),
                            int(e[2]),
                            int(e[3]),
                            (int(e[4][0]), int(e[4][1]), int(e[4][2]), int(e[4][3])),
                            (int(e[5][0]), int(e[5][1]), int(e[5][2]), int(e[5][3])),
                            (int(e[6][0]), int(e[6][1]), int(e[6][2]), int(e[6][3])),
                            (int(e[7][0]), int(e[7][1]), int(e[7][2]), int(e[7][3])),
                        )
                        for e in raw_extra
                    )
                    if self._verify_fs_extra_sigs(extra_sigs):
                        db_conn = bool(disk_hit["dbConnected"])
                        br_cnt = int(disk_hit["brainRootCount"])
                        sess_cnt = int(disk_hit["sessionCount"])
                        with _STORE_CACHE_LOCK:
                            if len(_HEALTH_CACHE) >= 32:
                                _HEALTH_CACHE.clear()
                            _HEALTH_CACHE[gkey] = (base_sig, extra_sigs, (db_conn, br_cnt, sess_cnt))
                        return {
                            "ok": True,
                            "schemaVersion": SCHEMA_VERSION,
                            "scannedAt": now_scanned_at(),
                            "dbConnected": db_conn,
                            "brainRootCount": br_cnt,
                            "sessionCount": sess_cnt,
                        }
                except (KeyError, IndexError, TypeError, ValueError) as exc:
                    _LOG.debug("Ignoring malformed health_v1 cache entry: %s", exc)

        db_conn = False
        had_err = bool(sig_has_err)
        rows_by_id: Dict[str, Dict[str, Any]] = {}
        with _STORE_CACHE_LOCK:
            db_hit = _DB_ROWS_CACHE.get(gkey)
        if not sig_has_err and db_hit is not None and db_hit[0] == db_sigs:
            db_conn = db_hit[1]
            rows_by_id = {cid: r for cid, r in db_hit[2].items()}
        else:
            def _merge_health(ex: Optional[Dict[str, Any]], inc: Dict[str, Any]) -> Dict[str, Any]:
                if ex is None:
                    return inc
                # Exact canonical UTC float timestamp tie-break matching _query_db_rows
                p, s = (inc, ex) if float(inc.get("mtime") or 0.0) >= float(ex.get("mtime") or 0.0) else (ex, inc)
                if s.get("_uris_raw_list"):
                    p.setdefault("_uris_raw_list", []).extend(s["_uris_raw_list"])
                if s.get("workspace_uris"):
                    p["workspace_uris"] = list(dict.fromkeys([*(p.get("workspace_uris") or ()), *(s.get("workspace_uris") or ())]))
                if s["tags"]:
                    p["tags"] = list(dict.fromkeys([*p["tags"], *s["tags"]]))
                if not p["title"] and s["title"]:
                    p["title"] = s["title"]
                if not p["preview"] and s["preview"]:
                    p["preview"] = s["preview"]
                if not p["parent_conversation_id"] and s["parent_conversation_id"]:
                    p["parent_conversation_id"] = s["parent_conversation_id"]
                return p

            for sub in APP_SUBDIRS:
                dbp = self.gemini_dir / sub / "conversation_summaries.db"
                if not _safe_is_file(dbp):
                    continue
                has_wal = os.path.exists(str(dbp) + "-wal")
                sfx_order = ("mode=ro", "mode=ro&immutable=1") if has_wal else ("mode=ro&immutable=1", "mode=ro")
                frows = None
                valid_table = False
                for sfx in sfx_order:
                    con: Optional[sqlite3.Connection] = None
                    try:
                        con = sqlite3.connect(f"file:{dbp}?{sfx}", uri=True, timeout=5.0)
                        if "immutable=1" not in sfx:
                            con.execute("PRAGMA busy_timeout=5000;")
                        ex_cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                        if "conversation_id" not in ex_cols:
                            frows = []
                            valid_table = False
                            break
                        valid_table = True
                        sql_cols = [
                            "conversation_id",
                            "title" if "title" in ex_cols else "NULL",
                            "preview" if "preview" in ex_cols else "NULL",
                            "workspace_uris" if "workspace_uris" in ex_cols else "NULL",
                            "parent_conversation_id" if "parent_conversation_id" in ex_cols else "NULL",
                            "tags" if "tags" in ex_cols else "NULL",
                            "CASE WHEN instr(raw_summary, CAST('bounty:' AS BLOB)) > 0 THEN raw_summary ELSE NULL END" if "raw_summary" in ex_cols else "NULL",
                            "last_modified_time" if "last_modified_time" in ex_cols else "NULL",
                        ]
                        frows = con.execute("SELECT " + ", ".join(sql_cols) + " FROM conversation_summaries").fetchall()
                        break
                    except (sqlite3.Error, OSError):
                        frows = None
                        valid_table = False
                    finally:
                        if con is not None:
                            try:
                                con.close()
                            except sqlite3.Error:
                                con = None
                if frows is None:
                    had_err = True
                    with _STORE_CACHE_LOCK:
                        fb = [dict(r) for r in _LAST_GOOD_DB_ROWS_BY_PATH.get(str(dbp), [])]
                    if fb:
                        db_conn = True
                        for r in fb:
                            cid_fb = r["conversation_id"]
                            fb_rec = {
                                "conversation_id": cid_fb,
                                "title": r.get("title") or "",
                                "preview": r.get("preview") or "",
                                "workspace_uris": list(r.get("workspace_uris") or ()),
                                "parent_conversation_id": r.get("parent_conversation_id") or "",
                                "tags": list(r.get("tags") or ()),
                                "mtime": float(r.get("mtime") or 0.0),
                                "_uris_raw_list": [],
                                "_uris_parsed": True,
                            }
                            rows_by_id[cid_fb] = _merge_health(rows_by_id.get(cid_fb), fb_rec)
                    continue
                if not valid_table:
                    continue
                db_conn = True
                for cid_r, title_r, prev_r, uris_r, pid_r, tags_r, rb_r, mt_r in frows:
                    cid = str(cid_r or "").strip()
                    if not cid:
                        continue
                    tlist = _extract_tags_list(tags_r) if tags_r else []
                    if isinstance(rb_r, (bytes, bytearray)):
                        for rbid in _BOUNTY_RAW_TAG_BYTES_RE.findall(rb_r):
                            ts = "bounty:" + rbid.decode("utf-8", errors="ignore")
                            if ts not in tlist:
                                tlist.append(ts)
                    rec = {
                        "conversation_id": cid,
                        "title": str(title_r or "").strip(),
                        "preview": str(prev_r or "").strip(),
                        "workspace_uris": [],
                        "parent_conversation_id": str(pid_r or "").strip(),
                        "tags": tlist,
                        "mtime": parse_iso_timestamp(mt_r) or 0.0,
                        "_uris_raw_list": [str(uris_r)] if uris_r else [],
                        "_uris_parsed": False,
                    }
                    rows_by_id[cid] = _merge_health(rows_by_id.get(cid), rec)

        db_ids = set(rows_by_id)
        fs_extra_candidates: List[Tuple[str, str]] = []
        for sub, br in broots_p:
            try:
                with os.scandir(str(br)) as it:
                    for entry in it:
                        ename = entry.name
                        if not ename.startswith(".") and ename not in db_ids:
                            try:
                                if entry.is_dir(follow_symlinks=True):
                                    fs_extra_candidates.append((sub, entry.path))
                            except OSError:
                                had_err = True
                                continue
            except OSError:
                had_err = True
                continue

        fs_extra_sigs_list: List[Tuple[str, int, int, int, Tuple[int, int, int, int], Tuple[int, int, int, int], Tuple[int, int, int, int], Tuple[int, int, int, int]]] = []
        if fs_extra_candidates:
            fs_err: List[bool] = []
            fs_rows = self._scan_fs_brain_rows(db_ids, broots_p, _had_err_out=fs_err)
            if fs_err:
                had_err = True
            rows_by_id.update(fs_rows)
            for _sub, dpath in fs_extra_candidates:
                try:
                    sst = os.stat(dpath)
                    dread = 1 if os.access(dpath, os.R_OK) else 0
                    if not dread:
                        had_err = True
                    sd = pathlib.Path(dpath)
                    tp_s = _fast_stat_sig(sd / ".system_generated" / "logs" / "transcript.jsonl")
                    w_s = _fast_stat_sig(sd / "walkthrough.md")
                    ip_s = _fast_stat_sig(sd / "implementation_plan.md")
                    tm_s = _fast_stat_sig(sd / "task.md")
                    if any(s == _ERR_STAT or (s != _MISSING_STAT and s[3] == 0) for s in (tp_s, w_s, ip_s, tm_s)):
                        had_err = True
                    fs_extra_sigs_list.append((dpath, int(sst.st_mtime_ns), int(sst.st_mode), dread, tp_s, w_s, ip_s, tm_s))
                except OSError:
                    had_err = True
                    continue

        root_ids, _ = _group_root_children(rows_by_id)
        sess_cnt = 0
        for rid in root_ids:
            row = rows_by_id[rid]
            if not row.get("_uris_parsed", True):
                uris_parsed: List[str] = list(row.get("workspace_uris") or ())
                for uraw in row.get("_uris_raw_list") or ():
                    if uraw and ("agent-lens-doctor-" in uraw or "/worktrees/" in uraw or "\\worktrees\\" in uraw):
                        uris_parsed.extend(_parse_workspace_uris(uraw))
                if uris_parsed:
                    row["workspace_uris"] = list(dict.fromkeys(uris_parsed))
                row["_uris_parsed"] = True
            if classify_session_row(row)[0] == "human":
                sess_cnt += 1

        br_cnt = len(broots_p)
        fs_extra_sigs = tuple(fs_extra_sigs_list)
        if not had_err:
            with _STORE_CACHE_LOCK:
                if len(_HEALTH_CACHE) >= 32:
                    _HEALTH_CACHE.clear()
                _HEALTH_CACHE[gkey] = (base_sig, fs_extra_sigs, (db_conn, br_cnt, sess_cnt))
            if eff_cache_home is not None:
                parse_cache_put(
                    eff_cache_home,
                    "health_v1",
                    "v2",
                    gkey,
                    base_sig,
                    {
                        "dbConnected": db_conn,
                        "brainRootCount": br_cnt,
                        "sessionCount": sess_cnt,
                        "fsExtraSigs": [
                            [d, dm, dmd, dr, list(tp_s), list(w_s), list(ip_s), list(tm_s)]
                            for d, dm, dmd, dr, tp_s, w_s, ip_s, tm_s in fs_extra_sigs
                        ],
                    },
                )
        return {
            "ok": True,
            "schemaVersion": SCHEMA_VERSION,
            "scannedAt": now_scanned_at(),
            "dbConnected": db_conn,
            "brainRootCount": br_cnt,
            "sessionCount": sess_cnt,
        }

    def _snapshot_cache_sig(self, repo_path: Optional[pathlib.Path], watched_extra: Sequence[str] = ()) -> Tuple[Any, ...]:
        gem_s = str(self.gemini_dir)
        home_s = str(self.home_dir)
        cfg_paths = [
            os.path.join(gem_s, "GEMINI.md"),
            os.path.join(gem_s, "config", "skills.json"),
            os.path.join(gem_s, "config", "config.json"),
            os.path.join(gem_s, "config", "mcp_config.json"),
            os.path.join(gem_s, "config", "projects"),
            os.path.join(str(self.global_agents_dir), "skills"),
            os.path.join(home_s, ".codex", "state_5.sqlite"),
            os.path.join(home_s, ".codex", "session_index.jsonl"),
            os.path.join(home_s, ".claude", "projects"),
            os.path.join(home_s, ".pi", "agent", "sessions"),
            str(self.code_root),
            *([os.path.expanduser(str(repo_path))] if repo_path else []),
            *watched_extra,
        ]
        return (
            self._db_wal_sigs(),
            tuple(_fast_stat_sig_str(os.path.join(gem_s, s, "brain")) for s in APP_SUBDIRS),
            _fast_paths_sig(cfg_paths),
        )

    def _ws_watch_paths(self, ws_list: Sequence[WorkspaceNode]) -> List[str]:
        out = []
        for ws in ws_list:
            wp = pathlib.Path(ws["fullPath"])
            out.extend(str(wp / s) for s in ("AGENTS.md", "GEMINI.md", ".agents/rules", ".agents/skills", ".agents/skills.json"))
            out.extend(str(m["fullPath"]) for m in ws.get("mounts", []) if m.get("fullPath"))
        return out

    def get_snapshot(self, limit: Optional[int] = None, include_system: bool = False, repo_path: Optional[pathlib.Path] = None, agent_lens_home: Optional[pathlib.Path] = None, worktree_filter: Optional[str] = None, session_filter: Optional[str] = None, _no_copy: bool = False) -> Dict[str, Any]:
        _ = agent_lens_home
        nwt, nsess = (worktree_filter or "").strip().replace("\\", "/").rstrip("/").lower(), (session_filter or "").strip().lower()
        skey = (str(self.home_dir), str(self.code_root), str(self.gemini_dir), str(self.global_agents_dir), limit, bool(include_system), str(repo_path or ""), nwt, nsess)
        with _STORE_CACHE_LOCK:
            hit = _SNAPSHOT_CACHE.get(skey)
        if hit is not None and (time.monotonic() - hit[1]) < _SNAP_TTL and self._snapshot_cache_sig(repo_path, hit[2]) == hit[0]:
            return hit[3] if _no_copy else _lazy_deepcopy(hit[3])

        from .config_scanner import scan_global_baseline, scan_workspaces
        from .external_sessions import scan_external_session_summaries
        cfg = _lazy_load_settings(home_dir=self.home_dir, cli_overrides={"code_root": self.code_root})
        gb = scan_global_baseline(self.home_dir, self.gemini_dir, self.global_agents_dir, self.code_root)
        user_ws = scan_workspaces(self.home_dir, self.code_root, self.gemini_dir, settings=cfg, extra_paths=[pathlib.Path(repo_path).expanduser()] if repo_path else None)
        audit_f = cached_run_audit(home_dir=self.home_dir, code_root=self.code_root, global_agents_dir=self.global_agents_dir, gemini_dir=self.gemini_dir, workspaces=user_ws, settings=cfg)
        workspaces = list(user_ws)

        db_conn, broots, sessions, rows_by_id, ch_by_root, hidden = self._build_session_index(workspaces, include_system=include_system)

        eff_lim = cfg.snapshot_sessions if limit is None else int(limit)
        ext_paths: Dict[str, pathlib.Path] = {}
        ext_sessions = scan_external_session_summaries(
            self.home_dir,
            workspaces,
            limit=max(80, eff_lim or 80),
            session_filter=nsess or None,
            activity=False,
            _out_paths=ext_paths,
        )
        if ext_sessions:
            ex_sids = {s["id"] for s in sessions}
            ws_map_ext = {ws["id"]: ws for ws in workspaces}
            ext_added = False
            for es in ext_sessions:
                if es["id"] in ex_sids:
                    continue
                sessions.append(es)
                ex_sids.add(es["id"])
                ext_added = True
                ew = ws_map_ext.get(str(es.get("workspaceId") or ""))
                if ew is not None:
                    ew["sessionCount"] = int(ew.get("sessionCount") or 0) + 1
                    if es.get("status") == "running":
                        ew["runningSessionCount"] = int(ew.get("runningSessionCount") or 0) + 1
            if ext_added:
                sessions.sort(key=lambda s: (1 if s["status"] == "running" else 0, parse_iso_timestamp(s["lastModifiedIso"]) or 0.0), reverse=True)
        cap = max(1, min(eff_lim, cfg.max_snapshot_sessions)) if eff_lim else cfg.snapshot_sessions
        selected = list(sessions[:cap])
        if len(sessions) > cap and (nwt or nsess):
            sel_ids = {s["id"] for s in selected}
            wt_base = nwt.rsplit("/", 1)[-1] if nwt else ""
            for c in sessions[cap:]:
                cid = c["id"]
                if cid in sel_ids:
                    continue
                cl, wsil, wsl = cid.lower(), str(c.get("workspaceId") or "").strip().lower(), str(c.get("workspaceLabel") or "").strip().lower()
                ruris = [str(u).replace("\\", "/").lower() for u in (rows_by_id.get(cid) or {}).get("workspace_uris", [])]
                hit_f = (
                    (nsess and (cl == nsess or nsess in cl))
                    or (nwt and (nwt in wsil or nwt in wsl or any(nwt in u for u in ruris) or (len(wt_base) >= 3 and (wsl == wt_base or any(f"/{wt_base}" in u for u in ruris)))))
                )
                if hit_f:
                    selected.append(c)
                    sel_ids.add(cid)

        # Hydrate activity trace signals ONLY for surviving selected external sessions (batch parse_cache!)
        if ext_paths:
            from .activity import batch_recent_traces, signals as _act_signals
            home_resolved = self.home_dir.resolve()
            sel_ext_paths: Dict[str, pathlib.Path] = {}
            for s in selected:
                if s.get("sourceApp") in ("codex", "claude", "pi"):
                    ep = ext_paths.get(s["id"])
                    if ep is not None:
                        try:
                            if ep.resolve().is_relative_to(home_resolved):
                                sel_ext_paths[s["id"]] = ep
                        except OSError:
                            continue
            if sel_ext_paths:
                ext_traces = batch_recent_traces(list(sel_ext_paths.values()))
                for s in selected:
                    ep = sel_ext_paths.get(s["id"])
                    if ep is not None:
                        s.update(_act_signals(ext_traces.get(ep)))

        # Pre-batch stat + load transcript_sum_v1 entries into memory cache in ONE round-trip
        tps_to_check: List[Tuple[pathlib.Path, bool]] = []
        for s in selected:
            if s.get("sourceApp") in ("codex", "claude", "pi"):
                continue
            sdir_b = self._find_brain_dir(s["id"], s["sourceApp"])
            if sdir_b is not None:
                tps_to_check.append((sdir_b / ".system_generated" / "logs" / "transcript.jsonl", False))
            for ch in ch_by_root.get(s["id"], ())[:MAX_CHILD_TRANSCRIPTS_TO_SCAN]:
                cid_b = str(ch.get("conversation_id") or "")
                if cid_b and (cd_b := self._find_brain_dir(cid_b, str(ch.get("source_app") or ""))):
                    tps_to_check.append((cd_b / ".system_generated" / "logs" / "transcript.jsonl", True))

        batch_sum_reqs: List[Tuple[str, Any, Tuple[Any, ...], Tuple[Any, ...]]] = []
        batch_cache_home: Optional[pathlib.Path] = None
        if tps_to_check:
            tp_sigs_map: Dict[str, Optional[Tuple[str, int, int, int, int, int]]] = {}
            full_sigs_map: Dict[str, Tuple[Any, ...]] = {}
            for cand_tp, _ in tps_to_check:
                ps_t = str(cand_tp)
                if ps_t not in tp_sigs_map:
                    tp_sigs_map[ps_t] = _readable_file_stat_sig(cand_tp)
                fp_t = cand_tp.parent / "transcript_full.jsonl"
                ps_f = str(fp_t)
                if ps_f not in full_sigs_map:
                    full_sigs_map[ps_f] = _optional_file_stat_sig(fp_t)
            for cand_tp, is_ch_b in tps_to_check:
                tp_sig = tp_sigs_map.get(str(cand_tp))
                if tp_sig is None:
                    continue
                real_tp = tp_sig[0]
                full_sig = full_sigs_map[str(cand_tp.parent / "transcript_full.jsonl")]
                t_sig = (tp_sig, full_sig)
                t_key = (real_tp, bool(is_ch_b), "v11-sum")
                with _STORE_CACHE_LOCK:
                    if (mhit := _PARSED_TRANSCRIPT_CACHE.get(t_key)) is not None and mhit[0] == t_sig:
                        continue
                if batch_cache_home is None:
                    batch_cache_home = _resolve_transcript_cache_home(real_tp, cache_home=self.home_dir)
                if batch_cache_home is not None:
                    batch_sum_reqs.append((f"{real_tp}|child={int(is_ch_b)}", (tp_sig, full_sig), t_key, t_sig))
        if batch_cache_home is not None and batch_sum_reqs:
            hits_map = _parse_cache_get_many(
                batch_cache_home,
                "transcript_sum_v1",
                "v2",
                [(dk, dsig) for dk, dsig, _, _ in batch_sum_reqs],
            )
            if hits_map:
                with _STORE_CACHE_LOCK:
                    for dk, _dsig, t_key, t_sig in batch_sum_reqs:
                        raw_h = hits_map.get(dk)
                        if raw_h is not None and (restored := _deserialize_transcript_sum(raw_h)) is not None:
                            if len(_PARSED_TRANSCRIPT_CACHE) >= _MAX_TRANSCRIPT_CACHE:
                                for ok in list(_PARSED_TRANSCRIPT_CACHE)[: _MAX_TRANSCRIPT_CACHE // 4]:
                                    _PARSED_TRANSCRIPT_CACHE.pop(ok, None)
                            _PARSED_TRANSCRIPT_CACHE[t_key] = (t_sig, restored)

        ws_by_id = {ws["id"]: ws for ws in workspaces}
        sum_batch_puts: List[Tuple[str, Any, Any]] = []
        enriched = [self._enrich_summary_signals(s, ws_by_id.get(s["workspaceId"]), gb["items"], audit_f, workspaces=workspaces, children=ch_by_root.get(s["id"], ()), _batch_puts=sum_batch_puts) for s in selected]
        if sum_batch_puts:
            eff_put_home = batch_cache_home or _resolve_transcript_cache_home(str(self.gemini_dir), cache_home=self.home_dir)
            if eff_put_home is not None:
                _parse_cache_put_many(eff_put_home, "transcript_sum_v1", "v2", sum_batch_puts)
        payload = {"schemaVersion": SCHEMA_VERSION, "scannedAt": now_scanned_at(), "dataSource": {"dbConnected": db_conn, "brainRoots": broots, "sessionTotal": len(sessions), "runningCount": sum(1 for s in sessions if s["status"] == "running"), "hiddenSystemCount": hidden}, "globalBaseline": gb, "workspaces": workspaces, "sessions": enriched, "auditFindings": audit_f}
        watched = list(dict.fromkeys([*self._ws_watch_paths(user_ws), *(str(ed / ".system_generated" / "logs" / "transcript.jsonl") for es in enriched[:24] if (ed := self._find_brain_dir(str(es["id"]), str(es.get("sourceApp") or ""))))]))
        with _STORE_CACHE_LOCK:
            if len(_SNAPSHOT_CACHE) >= _MAX_RESP_CACHE:
                _SNAPSHOT_CACHE.clear()
            _SNAPSHOT_CACHE[skey] = (self._snapshot_cache_sig(repo_path, watched), time.monotonic(), watched, payload if _no_copy else _lazy_deepcopy(payload))
        return payload

    def get_session_detail(self, session_id: str, repo_path: Optional[pathlib.Path] = None, agent_lens_home: Optional[pathlib.Path] = None, _no_copy: bool = False) -> Optional[Dict[str, Any]]:
        _ = agent_lens_home
        dkey = (str(self.home_dir), str(self.code_root), str(self.gemini_dir), str(self.global_agents_dir), str(session_id), str(repo_path or ""))
        with _STORE_CACHE_LOCK:
            hit = _SESSION_DETAIL_CACHE.get(dkey)
        if hit is not None and (time.monotonic() - hit[1]) < _DETAIL_TTL:
            if len(hit) == 4 and isinstance(hit[2], tuple) and (not hit[2] or isinstance(hit[2][0], tuple)):
                if self._snapshot_cache_sig(repo_path) == hit[0] and _fast_paths_sig_matches(hit[2]):
                    out_m = hit[3] if _no_copy else _lazy_deepcopy(hit[3])
                    if isinstance(out_m, dict) and out_m.get("lastModifiedIso"):
                        lm_ts = parse_iso_timestamp(out_m["lastModifiedIso"])
                        if lm_ts:
                            out_m["timeAgo"] = fmt_time_ago(lm_ts)
                    return out_m
            elif self._snapshot_cache_sig(repo_path, hit[2]) == hit[0]:
                out_m = hit[3] if _no_copy else _lazy_deepcopy(hit[3])
                if isinstance(out_m, dict) and out_m.get("lastModifiedIso"):
                    lm_ts = parse_iso_timestamp(out_m["lastModifiedIso"])
                    if lm_ts:
                        out_m["timeAgo"] = fmt_time_ago(lm_ts)
                return out_m

        eff_det_cache_home = (
            self.home_dir
            if _safe_is_dir(self.home_dir / ".agent-lens")
            else (pathlib.Path.home() if is_path_under_home(self.gemini_dir) else None)
        )
        base_det_sig = self._snapshot_cache_sig(repo_path)
        det_disk_key = "|".join(dkey)
        if eff_det_cache_home is not None and not str(session_id or "").strip().lower().startswith(("codex:", "claude:", "pi:")):
            disk_det = parse_cache_get(eff_det_cache_home, "session_detail_v1", _DETAIL_DISK_VERSION, det_disk_key, base_det_sig)
            if isinstance(disk_det, dict):
                try:
                    dw_entries = tuple((str(e[0]), int(e[1]), int(e[2]), int(e[3]), int(e[4])) for e in (disk_det.get("dwSigs") or ()))
                    det_payload = disk_det.get("payload")
                    if isinstance(det_payload, dict) and dw_entries:
                        if all(e[1:] != _ERR_STAT for e in dw_entries) and _fast_paths_sig_matches(dw_entries):
                            if det_payload.get("lastModifiedIso"):
                                lm_ts = parse_iso_timestamp(det_payload["lastModifiedIso"])
                                if lm_ts:
                                    det_payload["timeAgo"] = fmt_time_ago(lm_ts)
                            with _STORE_CACHE_LOCK:
                                if len(_SESSION_DETAIL_CACHE) >= _MAX_RESP_CACHE:
                                    _SESSION_DETAIL_CACHE.clear()
                                _SESSION_DETAIL_CACHE[dkey] = (base_det_sig, time.monotonic(), dw_entries, det_payload if _no_copy else _lazy_deepcopy(det_payload))
                            return det_payload if _no_copy else _lazy_deepcopy(det_payload)
                except (KeyError, IndexError, TypeError, ValueError) as exc:
                    _LOG.debug("Ignoring malformed session_detail_v1 cache entry: %s", exc)

        from .config_scanner import (
            build_skill_lookup,
            estimate_skill_preload_tokens,
            estimate_tokens,
            hook_files,
            scan_configured_hooks,
            scan_global_baseline,
            scan_workspaces,
        )
        from .external_sessions import get_external_session_detail
        from .origin import load_official_plugins_index

        cfg = _lazy_load_settings(home_dir=self.home_dir, cli_overrides={"code_root": self.code_root})
        gb = scan_global_baseline(self.home_dir, self.gemini_dir, self.global_agents_dir, self.code_root)
        global_items = gb["items"]
        user_ws = scan_workspaces(self.home_dir, self.code_root, self.gemini_dir, settings=cfg, extra_paths=[pathlib.Path(repo_path).expanduser()] if repo_path else None)
        workspaces = list(user_ws)
        if str(session_id or "").strip().lower().startswith(("codex:", "claude:", "pi:")):
            # A running agent can append events without touching its index or
            # project directory. Capture the exact file before the parser reads it.
            sources: List[Tuple[str, int, int, int, int]] = []

            def watch_source(path: pathlib.Path) -> None:
                sources.append((str(path), *_fast_stat_sig(path)))

            ext_det = get_external_session_detail(
                self.home_dir, workspaces, global_items, session_id, watch=watch_source,
            )
            if ext_det is not None:
                if (ext_det.get("evidencePartial") or not sources or not all(item[-1] for item in sources)
                        or not _fast_paths_sig_matches(sources)):
                    return ext_det
                watched_ext_sigs = tuple(sources) + _fast_paths_sig(self._ws_watch_paths(user_ws))
                with _STORE_CACHE_LOCK:
                    if len(_SESSION_DETAIL_CACHE) >= _MAX_RESP_CACHE:
                        _SESSION_DETAIL_CACHE.clear()
                    _SESSION_DETAIL_CACHE[dkey] = (base_det_sig, time.monotonic(), watched_ext_sigs, ext_det if _no_copy else _lazy_deepcopy(ext_det))
                return ext_det
            return None
        det_idx_err: List[bool] = []
        _, _, summaries, rows_by_id, ch_by_root, _ = self._build_session_index(workspaces, include_system=True, _had_err_out=det_idx_err)
        det_had_err = bool(det_idx_err)

        sum_by_id = {s["id"]: s for s in summaries}
        tid = session_id
        if tid not in sum_by_id and tid in rows_by_id and (par := rows_by_id[tid]["parent_conversation_id"]) in sum_by_id:
            tid = par
        summary = sum_by_id.get(tid)
        if summary is None:
            if (fb := self._find_brain_dir(session_id)) is None:
                ext_fallback = get_external_session_detail(self.home_dir, workspaces, global_items, session_id)
                if ext_fallback is not None:
                    return ext_fallback
                return None
            mt = fb.stat().st_mtime
            summary = {"id": session_id, "workspaceId": "unassigned", "workspaceLabel": "Unbound workspace", "title": _first_md_h1(fb) or f"Session {session_id[:8]}", "mode": "single", "modeLabel": "Single", "status": "idle", "statusLabel": "Idle", "timeAgo": fmt_time_ago(mt), "lastModifiedIso": ts_to_iso(mt), "stepCount": 0, "childCount": 0, "sourceApp": "antigravity", "sessionKind": "human", "linkedCardId": "", "durationSec": 0.0, "modifiedFileCount": 0, "anomalyCount": 0, "anomalySeverity": "none"}
            tid = session_id

        matched_ws = {ws["id"]: ws for ws in workspaces}.get(summary["workspaceId"])
        sdir = self._find_brain_dir(tid, summary["sourceApp"])
        tp = self._safe_transcript_path(sdir)
        tp_diag: List[str] = []
        if sdir is not None:
            cand_tp = sdir / ".system_generated" / "logs" / "transcript.jsonl"
            if os.path.lexists(str(cand_tp)) and (tp is None or not os.access(str(cand_tp), os.R_OK)):
                det_had_err = True
        parsed = parse_transcript_file(tp, actor_handle="@coordinator" if summary["mode"] == "swarm" else "@agent-main", is_child=False, cache_home=self.home_dir, _diag_out=tp_diag) if tp else parse_transcript_file(pathlib.Path("/nonexistent"))
        if tp_diag:
            det_had_err = True

        rec_hints = list(dict.fromkeys([*(parsed.get("workspaceHints") or []), *(parsed.get("toolPathHints") or [])]))
        if matched_ws is None and rec_hints:
            matched_ws, wsid, wslbl = _match_workspace(rec_hints, workspaces)
            if matched_ws is not None:
                summary = {**summary, "workspaceId": wsid, "workspaceLabel": wslbl}

        model_counts, models_used, tool_counts = Counter(parsed["modelCounts"]), list(parsed["models"]), Counter(parsed.get("toolCounts") or {})
        tot_in, tot_cache, tot_out = parsed["inputTokens"], parsed["cacheReadTokens"], parsed["outputTokens"]
        all_sk, all_fr, all_posts, ch_writes, ch_cmds, child_parsed = list(parsed["skillReads"]), list(parsed["fileReads"]), list(parsed["boardPosts"]), [], [], {}
        children = sorted(ch_by_root.get(tid, []), key=lambda c: (c["mtime"], c["agent_name"]))
        for ch in children[:MAX_CHILD_TRANSCRIPTS_TO_SCAN]:
            cid = ch["conversation_id"]
            if (cd := self._find_brain_dir(cid, ch["source_app"])):
                cand_ctp = cd / ".system_generated" / "logs" / "transcript.jsonl"
                ctp = self._safe_transcript_path(cd)
                if os.path.lexists(str(cand_ctp)) and (ctp is None or not os.access(str(cand_ctp), os.R_OK)):
                    det_had_err = True
                if ctp is not None:
                    ctp_diag: List[str] = []
                    cp = parse_transcript_file(ctp, actor_handle=f"@{ch['agent_name'] or cid[:8]}", is_child=True, cache_home=self.home_dir, _diag_out=ctp_diag)
                    if ctp_diag:
                        det_had_err = True
                    child_parsed[cid] = cp
                    model_counts.update(cp["modelCounts"])
                    tool_counts.update(cp.get("toolCounts") or {})
                    for m in cp["models"]:
                        if m not in models_used:
                            models_used.append(m)
                    tot_in, tot_cache, tot_out = tot_in + cp["inputTokens"], tot_cache + cp["cacheReadTokens"], tot_out + cp["outputTokens"]
                    all_sk.extend(cp["skillReads"])
                    all_fr.extend(cp["fileReads"])
                    all_posts.extend(cp["boardPosts"])
                    ch_writes.extend(cp.get("repoWrites") or [])
                    ch_cmds.extend(cp.get("cmdEvents") or [])

        primary_model = (parsed["modelCounts"].most_common(1)[0][0] if parsed["modelCounts"] else (model_counts.most_common(1)[0][0] if model_counts else "Antigravity Agent"))
        denom = tot_in + tot_cache
        token_stats: TokenStats = {"inputTokens": tot_in, "cacheReadTokens": tot_cache, "outputTokens": tot_out, "cacheHitRate": round(tot_cache / denom, 4) if denom > 0 else 0.0}

        ws_entries_det = _precompute_ws_entries(workspaces)
        row_meta_det = rows_by_id.get(tid)
        launch_uris = list(row_meta_det.get("workspace_uris") or []) if row_meta_det else []
        sel_ws_nodes: List[WorkspaceNode] = []
        if launch_uris:
            sel_ws_nodes, _, _ = _match_all_workspaces(launch_uris, workspaces, _ws_entries=ws_entries_det)
        if matched_ws is not None:
            sel_ws_nodes = [matched_ws, *(w for w in sel_ws_nodes if w["id"] != matched_ws["id"])]
        elif sel_ws_nodes:
            matched_ws = sel_ws_nodes[0]
            summary = {**summary, "workspaceId": matched_ws["id"], "workspaceLabel": str(matched_ws.get("label") or matched_ws["id"])}
        sel_ws_ids = {str(w["id"]) for w in sel_ws_nodes if w.get("id")}

        local_sk_roots = discover_local_skill_root_entries(self.home_dir, self.global_agents_dir, workspaces, gemini_dir=self.gemini_dir, settings=cfg)
        store_prefs = _dir_prefix_variants(cfg.store_dir, self.home_dir)
        gem_prefs = _dir_prefix_variants(self.gemini_dir, self.home_dir)
        sess_ws_list = list(sel_ws_nodes) if sel_ws_nodes else ([matched_ws] if matched_ws is not None else [])
        sess_ws_prefs = [pf for w in sess_ws_list if w.get("fullPath") for pf in _dir_prefix_variants(pathlib.Path(str(w["fullPath"])), self.home_dir)]
        sess_manifest_eps = collect_manifest_skill_entrypoints(self.home_dir, self.gemini_dir, cfg.store_dir, sess_ws_list, global_agents_dir=self.global_agents_dir)
        sess_edited = collect_edited_path_variants([parsed, *child_parsed.values()], self.home_dir)

        def _is_excluded_sr(sr_item: Mapping[str, Any]) -> bool:
            return is_bare_skill_source_read(
                sr_item,
                local_skill_roots=local_sk_roots,
                manifest_entrypoints=sess_manifest_eps,
                session_ws_prefixes=sess_ws_prefs,
                edited_paths=sess_edited,
                home_dir=self.home_dir,
                store_prefixes=store_prefs,
                gemini_prefixes=gem_prefs,
            )

        off_idx, sk_lookup = load_official_plugins_index(self.gemini_dir), build_skill_lookup(global_items, workspaces)
        sk_by_slug = _build_skill_slug_lookup(global_items, workspaces, preferred_workspaces=sess_ws_list)
        raw_turns = [{**rt, "skillReads": list(rt["skillReads"]), "artifactsTouched": list(rt["artifactsTouched"]), "models": list(rt["models"]), "toolCounts": Counter(rt.get("toolCounts") or {}), "fileReads": list(rt.get("fileReads") or [])} for rt in parsed["rawTurns"]]

        extra_step_wakes: Dict[int, List[str]] = {}
        seen_turn_pm: Set[Tuple[int, str]] = set()
        for rt_i, rt_check in enumerate(raw_turns, start=1):
            for ex_sr in rt_check["skillReads"]:
                if not _is_excluded_sr(ex_sr):
                    ex_sl = str(ex_sr.get("slug") or "").strip().lower()
                    if ex_sl:
                        seen_turn_pm.add((rt_i, ex_sl))
                        seen_turn_pm.add((rt_i, slugify_id(ex_sl, fallback="")))

        for pme in parsed.get("promptMentionEvents") or ():
            pm_slug = str(pme.get("slug") or "").strip().lower()
            pm_pref = str(pme.get("prefix") or "").strip().lower()
            if not pm_slug:
                continue
            pm_norm = slugify_id(pm_slug, fallback="")
            slug_hit = None if pm_pref == "system" else (sk_by_slug.get(pm_slug) or (sk_by_slug.get(pm_norm) if pm_norm else None))
            if pm_pref != "system" and slug_hit is None:
                continue
            pm_turn = int(pme.get("turn") or 1)
            pm_step = int(pme.get("step") or 0)
            canon_key = pm_slug if pm_pref == "system" else slugify_id(str(slug_hit["name"]), fallback=pm_slug)
            if (pm_turn, canon_key) in seen_turn_pm:
                continue
            seen_turn_pm.add((pm_turn, canon_key))
            sr_pm = {
                "path": f"builtin://{pm_slug}/SKILL.md" if pm_pref == "system" else (str(slug_hit.get("path") or "") or f"{slug_hit['name']}/SKILL.md"),
                "slug": canon_key,
                "prefix": pm_pref,
                "step": pm_step,
                "turn": pm_turn,
                "tool": "prompt_mention",
                "ts": pme.get("ts"),
                "isSkillFile": True,
            }
            all_sk.append(sr_pm)
            if 1 <= pm_turn <= len(raw_turns):
                raw_turns[pm_turn - 1]["skillReads"].append(sr_pm)
            disp_wake = "computer-use" if pm_pref == "system" else str(slug_hit["name"])
            w_lst = extra_step_wakes.setdefault(pm_step, [])
            if disp_wake not in w_lst:
                w_lst.append(disp_wake)

        from .run_timing import native_window
        from .run_usage import RunUsage
        run_usage = RunUsage(global_items)
        eff_all_sk = [sr for sr in all_sk if not _is_excluded_sr(sr)]
        trig_by_key, trig_names = {}, set()
        skill_display_map: Dict[str, str] = {}
        for sr in eff_all_sk:
            info = _classify_skill_path(sr["path"], sk_lookup, matched_ws, self.gemini_dir, official_plugins_index=off_idx, skill_slug_lookup=sk_by_slug, prefix=str(sr.get("prefix") or ""))
            step_lbl = f"Step {sr['step']}: " if sr.get("step") is not None else ""
            via_tool = str(sr.get("tool") or "read_file")
            run_usage.add("skill", info["name"], "context" if via_tool in ("prompt_mention", "preactivated") else "read", path=info["path"])
            reason_lbl = f"{step_lbl}invoked via @mention" if via_tool == "prompt_mention" else (f"{step_lbl}pre-activated in session" if via_tool == "preactivated" else f"{step_lbl}loaded via {via_tool}")
            trig_by_key.setdefault(info["id"], {**info, "reason": reason_lbl})
            trig_names.add(info["name"])
            for k_dm in (str(sr.get("slug") or "").strip().lower(), info["name"].strip().lower(), slugify_id(info["name"], fallback="")):
                if k_dm:
                    skill_display_map[k_dm] = info["name"]
        valid_wakes = (
            {str(sr.get("slug") or "").strip().lower() for sr in eff_all_sk if sr.get("slug")}
            | {slugify_id(n, fallback="") for n in trig_names if n}
            | {n.strip().lower() for n in trig_names if n}
        )
        invoked_sk_paths = {
            p_norm
            for sr in eff_all_sk
            for p_cand in (sr.get("path"), _classify_skill_path(sr["path"], sk_lookup, matched_ws, self.gemini_dir, official_plugins_index=off_idx, skill_slug_lookup=sk_by_slug, prefix=str(sr.get("prefix") or "")).get("path"))
            if p_cand and not str(p_cand).startswith("builtin://") and (p_norm := str(p_cand).replace("\\", "/"))
        }

        read_reals = set()
        for fr in all_fr:
            read_reals.add(fr["path"])
            try:
                read_reals.add(os.path.realpath(fr["path"]))
            except OSError:
                continue

        ws_touch: Dict[str, Dict[str, Any]] = {
            str(w["id"]): {"ws": w, "readCount": 0, "writeCount": 0, "cmdCount": 0, "firstTurn": 1 if str(w["id"]) in sel_ws_ids else 0}
            for w in sel_ws_nodes
            if w.get("id")
        }

        touch_ws_memo: Dict[str, Optional[WorkspaceNode]] = {}

        def _touch_ws_for_path(raw_p: str, kind_k: str, turn_k: int) -> None:
            if not raw_p or not str(raw_p).startswith("/"):
                return
            p_key = str(raw_p)
            if p_key in touch_ws_memo:
                ws_hit = touch_ws_memo[p_key]
            else:
                ws_hit, _, _ = _match_workspace([p_key], workspaces, _ws_entries=ws_entries_det)
                touch_ws_memo[p_key] = ws_hit
            if ws_hit is None or not ws_hit.get("id"):
                return
            wid_h = str(ws_hit["id"])
            rec_w = ws_touch.setdefault(wid_h, {"ws": ws_hit, "readCount": 0, "writeCount": 0, "cmdCount": 0, "firstTurn": 0})
            if kind_k in ("readCount", "writeCount", "cmdCount"):
                rec_w[kind_k] = int(rec_w[kind_k]) + 1
            if turn_k > 0 and (int(rec_w["firstTurn"]) == 0 or turn_k < int(rec_w["firstTurn"])):
                rec_w["firstTurn"] = turn_k

        for fr in all_fr:
            fp_r = str(fr.get("path") or "").strip()
            if not fp_r or _is_mounted_skill_doc_path(fp_r, invoked_sk_paths) or _is_brain_artifact_path(fp_r, self.home_dir, self.gemini_dir):
                continue
            if fp_r.endswith(("/SKILL.md", "\\SKILL.md")) and _is_excluded_sr({"path": fp_r, "tool": fr.get("tool") or "read_file"}):
                continue
            _touch_ws_for_path(fp_r, "readCount", int(fr.get("turn") or 1))
        for wp_w, wt_w in [*(parsed.get("repoWrites") or []), *ch_writes]:
            if wp_w and not _is_ephemeral_tmp_write(wp_w, matched_ws):
                _touch_ws_for_path(str(wp_w), "writeCount", int(wt_w or 1))
        for cwd_p, cwd_t, _cwd_s in [*(parsed.get("cmdCwds") or []), *(it for cp in child_parsed.values() for it in (cp.get("cmdCwds") or ()))]:
            _touch_ws_for_path(str(cwd_p), "cmdCount", int(cwd_t or 1))
        for tph in [*(parsed.get("toolPathHints") or []), *(it for cp in child_parsed.values() for it in (cp.get("toolPathHints") or ()))]:
            _touch_ws_for_path(str(tph), "", 1)
        for cf_p, cf_s, cf_t in [*(parsed.get("connectedFolders") or []), *(it for cp in child_parsed.values() for it in (cp.get("connectedFolders") or ()))]:
            if int(cf_s or 0) > 1:
                _touch_ws_for_path(str(cf_p), "", int(cf_t or 1))

        selected_ws_items: List[Dict[str, Any]] = []
        for sws in sel_ws_nodes:
            swid = str(sws["id"])
            st_w = ws_touch.get(swid) or {"readCount": 0, "writeCount": 0, "cmdCount": 0, "firstTurn": 1}
            selected_ws_items.append({
                "id": swid,
                "label": str(sws.get("label") or swid),
                "relPath": str(sws.get("relPath") or ""),
                "fullPath": str(sws.get("fullPath") or ""),
                "role": "selected",
                "readCount": int(st_w["readCount"]),
                "writeCount": int(st_w["writeCount"]),
                "cmdCount": int(st_w["cmdCount"]),
                "firstTurn": int(st_w["firstTurn"] or 1),
            })
        accessed_ws_records = [
            rec_w for wid_k, rec_w in ws_touch.items()
            if wid_k not in sel_ws_ids and (int(rec_w["readCount"]) + int(rec_w["writeCount"]) + int(rec_w["cmdCount"]) > 0 or int(rec_w["firstTurn"]) > 0)
        ]
        accessed_ws_records.sort(key=lambda r_w: (int(r_w["firstTurn"] or 999), -(int(r_w["writeCount"]) * 3 + int(r_w["readCount"]) + int(r_w["cmdCount"])), str(r_w["ws"].get("label") or "")))
        accessed_ws_nodes: List[WorkspaceNode] = [r_w["ws"] for r_w in accessed_ws_records]
        accessed_ws_items: List[Dict[str, Any]] = [
            {
                "id": str(r_w["ws"]["id"]),
                "label": str(r_w["ws"].get("label") or r_w["ws"]["id"]),
                "relPath": str(r_w["ws"].get("relPath") or ""),
                "fullPath": str(r_w["ws"].get("fullPath") or ""),
                "role": "accessed",
                "readCount": int(r_w["readCount"]),
                "writeCount": int(r_w["writeCount"]),
                "cmdCount": int(r_w["cmdCount"]),
                "firstTurn": int(r_w["firstTurn"] or 1),
            }
            for r_w in accessed_ws_records
        ]
        extra_ws_nodes: List[WorkspaceNode] = [*sel_ws_nodes[1:], *accessed_ws_nodes]
        scoped_ws_ids = tuple(
            dict.fromkeys(
                str(w["id"])
                for w in ([matched_ws, *sel_ws_nodes, *accessed_ws_nodes] if matched_ws is not None else [*sel_ws_nodes, *accessed_ws_nodes])
                if w is not None and w.get("id")
            )
        )
        audit_f = cached_run_audit(
            home_dir=self.home_dir,
            code_root=self.code_root,
            global_agents_dir=self.global_agents_dir,
            gemini_dir=self.gemini_dir,
            workspaces=user_ws,
            settings=cfg,
            workspace_filter=scoped_ws_ids,
        )

        dist = _distill_session_signals(parsed, matched_ws, self.home_dir, extra_repo_writes=ch_writes, extra_cmd_events=ch_cmds, global_items=global_items, audit_findings=audit_f, extra_workspaces=extra_ws_nodes)
        dup_slugs = dist["duplicateSkillSlugs"]
        awakened, seen_aw, ws_sk_idx = [], set(), {}
        if global_items:
            g0 = global_items[0]
            seen_aw.add(g0["id"])
            awakened.append({"id": g0["id"], "name": "Global Rules (GEMINI.md)", "scope": "global", "scopeLabel": "Global Rule", "triggered": True, "triggerKind": "auto_injected", "triggerLabel": "Auto-injected", "origin": g0.get("origin") or "custom", "originLabel": g0.get("originLabel") or "Custom", "stateText": g0["subtitle"], "path": g0["fullPath"], "reason": "Auto-loaded global rules for every session", "excerpt": g0["excerpt"], "fileUrl": g0["fileUrl"]})
        for sw_i, sws in enumerate(sel_ws_nodes if sel_ws_nodes else ([matched_ws] if matched_ws else ())):
            if sws is None:
                continue
            sw_lbl = str(sws.get("label") or sws.get("id") or "").strip()
            for m in sws.get("mounts", []):
                if m["id"] in seen_aw:
                    continue
                seen_aw.add(m["id"])
                mo, ml = m.get("origin") or "custom", m.get("originLabel") or "Custom"
                if m["kind"] == "rule":
                    r_name = f"{sw_lbl}/{m['shortName']}" if (len(sel_ws_nodes) > 1 and sw_lbl and "/" not in str(m["shortName"])) else m["shortName"]
                    awakened.append({"id": m["id"], "name": r_name, "scope": "workspace", "scopeLabel": "Workspace Rule", "triggered": True, "triggerKind": "auto_injected", "triggerLabel": "Auto-injected", "origin": mo, "originLabel": ml, "stateText": f"Workspace rule auto-loaded · {m['lines']} lines", "path": m["fullPath"], "reason": "Auto-loaded workspace rules (also read explicitly in run)" if m["fullPath"] in read_reals else "Auto-loaded workspace rules for this directory", "excerpt": m["excerpt"], "fileUrl": m["fileUrl"]})
                elif sw_i == 0 or m["shortName"] not in ws_sk_idx:
                    hi = trig_by_key.get(m["id"])
                    ih = hi is not None or m["shortName"] in trig_names
                    ws_sk_idx[m["shortName"]] = len(awakened)
                    awakened.append({"id": m["id"], "name": m["shortName"], "scope": "workspace", "scopeLabel": "Workspace + Global Duplicate" if m["shortName"] in dup_slugs else "Workspace Skill", "triggered": ih, "triggerKind": "invoked" if ih else "dormant", "triggerLabel": "Called in run" if ih else "Dormant", "origin": mo, "originLabel": ml, "stateText": f"Called in run · {m['lines']} lines" if ih else "Dormant", "path": m["fullPath"], "reason": hi["reason"] if hi else ("Read SKILL.md in run trace" if ih else "Not invoked in this run"), "excerpt": m["excerpt"], "fileUrl": m["fileUrl"]})
        for aws in accessed_ws_nodes:
            aw_lbl = str(aws.get("label") or aws.get("id") or "").strip()
            for m in aws.get("mounts", []):
                if m.get("kind") != "rule" or m["id"] in seen_aw:
                    continue
                mp_f = str(m.get("fullPath") or "")
                try:
                    mp_real = os.path.realpath(mp_f) if mp_f else ""
                except OSError:
                    mp_real = mp_f
                if mp_f in read_reals or (mp_real and mp_real in read_reals):
                    seen_aw.add(m["id"])
                    mo, ml = m.get("origin") or "custom", m.get("originLabel") or "Custom"
                    r_name = f"{aw_lbl}/{m['shortName']}" if (aw_lbl and "/" not in str(m["shortName"])) else m["shortName"]
                    awakened.append({"id": m["id"], "name": r_name, "scope": "workspace", "scopeLabel": "Accessed Workspace Rule", "triggered": True, "triggerKind": "auto_injected", "triggerLabel": "Read in run", "origin": mo, "originLabel": ml, "stateText": f"Accessed workspace rule · {m['lines']} lines", "path": mp_f, "reason": f"Read rule file while accessing workspace {aw_lbl}", "excerpt": m["excerpt"], "fileUrl": m["fileUrl"]})
        for gi in global_items:
            if gi["kind"] != "skill" or gi["id"] in seen_aw:
                continue
            seen_aw.add(gi["id"])
            gn = gi["title"].replace("Global Skill · ", "").replace("Plugin Skill · ", "").replace("全局技能 · ", "").strip()
            is_pl = bool(gi.get("pluginName")) or "/plugins/" in str(gi.get("fullPath") or "").lower()
            hi = trig_by_key.get(gi["id"])
            ih = hi is not None or gn in trig_names
            if gn in ws_sk_idx:
                ex = awakened[ws_sk_idx[gn]]
                ex["scopeLabel"] = "Workspace + Global Duplicate"
                if ih and not ex["triggered"]:
                    ex.update({"triggered": True, "triggerKind": "invoked", "triggerLabel": "Called in run", "stateText": f"Called in run · {gi['lines']} lines", **({"reason": hi["reason"]} if hi else {})})
                continue
            awakened.append({"id": gi["id"], "name": gn, "scope": "plugin" if is_pl else "global", "scopeLabel": "Plugin Skill" if is_pl else "Global Skill", "triggered": ih, "triggerKind": "invoked" if ih else "dormant", "triggerLabel": "Called in run" if ih else "Dormant", "origin": gi.get("origin") or "custom", "originLabel": gi.get("originLabel") or "Custom", "stateText": f"Called in run · {gi['lines']} lines" if ih else "Dormant", "path": gi["fullPath"], "reason": hi["reason"] if hi else ("Read global skill in run trace" if ih else "Not invoked in this run"), "excerpt": gi["excerpt"], "fileUrl": gi["fileUrl"]})
        for k, info in trig_by_key.items():
            if k not in seen_aw:
                seen_aw.add(k)
                awakened.append({"id": k, "name": info["name"], "scope": info["scope"], "scopeLabel": info["scopeLabel"], "triggered": True, "triggerKind": "invoked", "triggerLabel": "Called in run", "origin": info.get("origin") or "custom", "originLabel": info.get("originLabel") or "Custom", "stateText": f"Called in run · {info.get('originLabel') or info['scopeLabel']}", "path": info["path"], "reason": info["reason"], "excerpt": info["excerpt"], "fileUrl": info["fileUrl"]})

        if raw_turns and children:
            for ch in children[:MAX_CHILD_TRANSCRIPTS_TO_SCAN]:
                if not (cp := child_parsed.get(ch["conversation_id"])):
                    continue
                cn_low = (ch["agent_name"] or "").lower()
                tt = next((rt for rt in raw_turns if cn_low and cn_low in rt["spawnedWorkers"]), None)
                if tt is None and (cts := cp.get("firstTs") or (ch["mtime"] if ch["mtime"] > 0 else None)) is not None:
                    tt = next((rt for i, rt in enumerate(raw_turns) if rt.get("startTs") is not None and cts >= rt["startTs"] and (i + 1 >= len(raw_turns) or raw_turns[i + 1].get("startTs") is None or cts < raw_turns[i + 1]["startTs"])), None)
                tt = tt or raw_turns[-1]
                tt["skillReads"].extend(cp["skillReads"])
                tt["toolCounts"].update(cp.get("toolCounts") or {})
                for cfr in cp.get("fileReads") or ():
                    cfp = str(cfr.get("path") or "").strip()
                    if cfp and cfp not in tt["fileReads"]:
                        tt["fileReads"].append(cfp)
                for cm in cp.get("models") or ():
                    if cm and cm not in tt["models"]:
                        tt["models"].append(cm)
                for an in cp["artifactsTouched"]:
                    if an not in tt["artifactsTouched"]:
                        tt["artifactsTouched"].append(an)

        turns: List[SessionTurn] = []
        turn_skills_map: Dict[int, List[str]] = {}
        skill_sequence: List[Dict[str, Any]] = []
        for idx_t, rt in enumerate(raw_turns, start=1):
            seen_ts, t_skills = set(), []
            ordered_srs = sorted(enumerate(rt["skillReads"]), key=lambda it_sr: (int(it_sr[1]["step"]) if isinstance(it_sr[1].get("step"), int) else -1, it_sr[0]))
            for _sr_ord, sr in ordered_srs:
                if _is_excluded_sr(sr):
                    continue
                info = _classify_skill_path(sr["path"], sk_lookup, matched_ws, self.gemini_dir, official_plugins_index=off_idx, skill_slug_lookup=sk_by_slug, prefix=str(sr.get("prefix") or ""))
                step_val = sr.get("step") if isinstance(sr.get("step"), int) else None
                if info["id"] not in seen_ts:
                    seen_ts.add(info["id"])
                    t_skills.append({"id": info["id"], "name": info["name"], "origin": info.get("origin") or "custom", "originLabel": info.get("originLabel") or "Custom", "step": step_val, "path": info["path"]})
                if skill_sequence and skill_sequence[-1]["id"] == info["id"]:
                    skill_sequence[-1]["endTurnIndex"] = max(int(skill_sequence[-1]["endTurnIndex"]), idx_t)
                else:
                    skill_sequence.append({
                        "id": info["id"],
                        "name": info["name"],
                        "scope": info["scope"],
                        "scopeLabel": info["scopeLabel"],
                        "origin": info.get("origin") or "custom",
                        "turnIndex": idx_t,
                        "endTurnIndex": idx_t,
                        "stepIndex": step_val,
                        "path": info["path"],
                        "trigger": str(sr.get("tool") or "read_file"),
                    })
            turn_skills_map[idx_t] = [sk_it["name"] for sk_it in t_skills]
            t_reads: List[str] = []
            for rfp in rt.get("fileReads") or ():
                s_rfp = str(rfp).strip()
                if not s_rfp or _is_mounted_skill_doc_path(s_rfp, invoked_sk_paths):
                    continue
                n_rfp, _ = _normalize_read_rel_path(s_rfp, matched_ws, self.home_dir, self.gemini_dir, extra_workspaces=extra_ws_nodes)
                if n_rfp and n_rfp not in t_reads:
                    t_reads.append(n_rfp)
            t_tools = [{"name": tn, "count": int(cnt)} for tn, cnt in (rt.get("toolCounts") or Counter()).most_common()]
            ss, es = rt.get("startStep"), rt.get("endStep")
            srange = (f"Step {ss}" if ss == es else f"Steps {ss}-{es}") if (isinstance(ss, int) and isinstance(es, int)) else (f"Step {ss}" if isinstance(ss, int) else "")
            tu = int((dist.get("turnUnresolvedErrorCounts") or {}).get(idx_t, 0))
            tsev = str(dist["turnSeverity"].get(idx_t, "none"))
            terrs = tu if tu > 0 else (int(rt.get("errorCount") or 0) if tsev != "none" else 0)
            if tsev == "none" and tu > 0:
                tsev = "warn"
            turns.append({"id": f"turn-{idx_t}", "turnIndex": idx_t, "timestamp": ts_to_local_hhmm(rt.get("startTs")), "userPrompt": rt["userPrompt"], "fullPrompt": rt["fullPrompt"], "slashCommand": rt["slashCommand"], "stepRange": srange, "models": rt["models"], "triggeredSkills": t_skills, "toolCallCount": rt["toolCallCount"], "toolUsage": t_tools, "filesRead": t_reads, "artifactsTouched": rt["artifactsTouched"], "durationSec": float(dist["turnDurations"].get(idx_t, 0.0)), "filesModified": list(dist["perTurnFiles"].get(idx_t) or []), "errorCount": terrs, "errorSummaries": list(rt.get("errorSummaries") or []) if terrs > 0 else [], "hasAnomaly": tsev != "none", "severity": tsev})

        artifacts = _scan_brain_artifacts(sdir)
        sw_meta = parsed["swarmWorkers"]
        has_multi = bool(children or sw_meta or parsed["subagents"])
        eff_mode = "swarm" if (parsed["hasSwarmTool"] or sw_meta) else ("subagent" if ((children or parsed["subagents"]) and summary["mode"] == "single") else summary["mode"])
        coord_h = "@coordinator" if (eff_mode == "swarm" or has_multi) else "@agent-main"
        trig_str = ", ".join(a["name"] for a in awakened if a["triggerKind"] == "invoked") or "Auto-injected rules only"
        roster: List[RosterMember] = [{"id": f"roster-{tid[:12]}-root", "handle": coord_h, "role": "Coordinator" if eff_mode == "swarm" else ("Lead" if has_multi else "Main"), "model": primary_model, "status": summary["status"].capitalize(), "stepCount": summary["stepCount"] or parsed["stepCount"], "sleeping": False, "isVerifier": False, "conversationId": tid, "brief": parsed["swarmTitle"] or summary["title"], "detail": f"Session ID: {tid}\nWorkspace: {summary['workspaceLabel']}\nArtifacts: {len(artifacts)} · Awakened skills: {trig_str}"}]
        seen_h = {coord_h}
        for ch in children:
            cid, an = ch["conversation_id"], ch["agent_name"] or ch["conversation_id"][:8]
            h, meta, cp = f"@{an}", sw_meta.get(an) or {}, child_parsed.get(cid)
            seen_h.add(h)
            ch_run = recorded_status(ch) == "running"
            is_v = any(w in an.lower() for w in ("verif", "audit", "review"))
            roster.append({"id": f"roster-{cid[:12]}", "handle": h, "role": "Verifier" if is_v else ("Monitor" if "monitor" in an.lower() else ("Swarm Worker" if ch.get("is_swarm_worker") or eff_mode == "swarm" else "Subagent")), "model": ((cp["modelCounts"].most_common(1)[0][0] if cp and cp["modelCounts"] else "") or meta.get("model") or primary_model), "status": "Running" if ch_run else ("Recycled" if ch.get("killed") or meta.get("status") in ("Recycled", "已回收") else "Idle / Done"), "stepCount": ch["step_count"], "sleeping": not ch_run, "isVerifier": is_v, "conversationId": cid, "brief": (meta.get("brief") or f"Sub-session {an} ({ch['step_count']} steps)")[:140], "detail": meta.get("brief") or f"Sub-session ID: {cid}\nTotal steps: {ch['step_count']}"})
        for wn, meta in sw_meta.items():
            if (h := f"@{wn}") not in seen_h:
                seen_h.add(h)
                is_v = "verif" in wn.lower() or "audit" in wn.lower()
                roster.append({"id": f"roster-swarm-{slugify_id(wn)}", "handle": h, "role": "Verifier" if is_v else ("Monitor" if "monitor" in wn.lower() else "Swarm Worker"), "model": meta.get("model") or primary_model, "status": meta.get("status") or "Dispatched", "stepCount": 0, "sleeping": True, "isVerifier": is_v, "conversationId": "", "brief": (meta.get("brief") or f"Swarm worker @{wn}")[:140], "detail": meta.get("brief") or f"Swarm worker @{wn}"})
        for i, sa in enumerate(parsed["subagents"]):
            if sa["handle"] not in seen_h:
                seen_h.add(sa["handle"])
                is_v = "verif" in sa["handle"].lower()
                roster.append({"id": f"roster-sub-{i}-{slugify_id(sa['handle'])}", "handle": sa["handle"], "role": "Verifier" if is_v else sa["role"], "model": sa["model"], "status": sa["status"], "stepCount": 0, "sleeping": True, "isVerifier": is_v, "conversationId": "", "brief": sa["brief"], "detail": sa["detail"]})

        all_posts.sort(key=lambda p: p.get("timestamp") or "")
        if not all_posts:
            all_posts = [{"id": f"post-art-{i}-{a['id']}", "actor": coord_h, "target": a["title"], "stepTag": "Artifact", "timestamp": summary["lastModifiedIso"], "summary": (a["preview"].splitlines()[0] if a["preview"] else a["subtitle"])[:96], "detail": a["preview"]} for i, a in enumerate(artifacts[:4])]

        final_s = {**summary, "durationSec": dist["durationSec"], "modifiedFileCount": dist["modifiedFileCount"], "anomalyCount": dist["anomalyCount"], "anomalySeverity": dist["anomalySeverity"], "issueCategory": dist["issueCategory"], "issueCounts": dict(dist["issueCounts"])}
        if eff_mode in ("swarm", "subagent"):
            final_s.update({"mode": eff_mode, "modeLabel": f"{'Swarm' if eff_mode == 'swarm' else 'Subagent'} ({len(roster)})"})
        elif primary_model and final_s["mode"] == "single":
            final_s["modeLabel"] = primary_model
        if bool(parsed.get("approx")) or any(bool(cp.get("approx")) for cp in child_parsed.values()):
            final_s["approx"] = True

        _apply_session_outcome(final_s, last_turn_err=bool(turns and int((dist.get("turnUnresolvedErrorCounts") or {}).get(len(turns), 0)) > 0), unres_cat=str(dist.get("unresolvedCategory") or "none"))

        all_mcp = set(parsed.get("mcpInvocations") or ()) | {m for cp in child_parsed.values() for m in (cp.get("mcpInvocations") or ())}
        cardiogram = _build_cardiogram(parsed, dist, final_s, roster, children, child_parsed)
        oscilloscope = _build_oscilloscope(
            parsed, dist, final_s, roster, children, child_parsed, awakened, matched_ws, self.home_dir,
            valid_wake_slugs=valid_wakes,
            extra_workspaces=extra_ws_nodes,
            extra_step_wakes=extra_step_wakes,
            turn_skills_map=turn_skills_map,
            skill_display_map=skill_display_map,
        )
        equip, eq_cnts = _build_equipment_chips(self.home_dir, self.gemini_dir, matched_ws, global_items, awakened, audit_f, dup_slugs, all_mcp)
        ch_handles = {str(ch["conversation_id"]): f"@{str(ch.get('agent_name') or ch['conversation_id'][:8]).strip()}" for ch in children if ch.get("conversation_id")}
        deliverables, tmp_files = _build_deliverables_and_tmp(parsed, child_parsed, matched_ws, self.home_dir, artifacts, final_s["status"] == "running", len(turns), child_handle_map=ch_handles, extra_workspaces=extra_ws_nodes)

        conn_disp: List[str] = []
        for cf_raw, _cfs, _cft in [*(parsed.get("connectedFolders") or []), *(it for cp in child_parsed.values() for it in (cp.get("connectedFolders") or ()))]:
            if str(cf_raw).startswith("/"):
                dp_cf = display_path(pathlib.Path(str(cf_raw)), self.home_dir)
                if dp_cf not in conn_disp:
                    conn_disp.append(dp_cf)
        cfg_hooks = scan_configured_hooks(self.home_dir, self.gemini_dir, ws_path=pathlib.Path(matched_ws["fullPath"]) if matched_ws else None)
        hook_names = list(dict.fromkeys(str(hk.get("name") or "") for hk in cfg_hooks if hk.get("name")))[:8]
        net_steps, app_steps, blk_steps = set(), set(), set()
        bypass_cnt = 0
        for st_o in oscilloscope.get("steps") or ():
            si_o = int(st_o.get("stepIndex") or 0)
            pfs_o = set(st_o.get("permFlags") or ())
            if "network" in pfs_o or "sandbox_bypass" in pfs_o:
                net_steps.add(si_o)
            if "sandbox_bypass" in pfs_o:
                bypass_cnt += 1
            if "approval" in pfs_o:
                app_steps.add(si_o)
            if "blocked" in pfs_o or st_o.get("category") == "permission":
                blk_steps.add(si_o)
        perm_events_out: List[Dict[str, Any]] = []
        home_pref_str = str(self.home_dir).rstrip("/")
        for pev in [*(parsed.get("permEvents") or []), *(it for cp in child_parsed.values() for it in (cp.get("permEvents") or ()))] :
            det_ev = str(pev.get("detail") or "")
            if home_pref_str and home_pref_str in det_ev:
                det_ev = det_ev.replace(home_pref_str, "~")
            perm_events_out.append({
                "kind": str(pev.get("kind") or "info"),
                "stepIndex": int(pev.get("step") or 0),
                "turnIndex": int(pev.get("turn") or 1),
                "summary": scrub_sensitive_text(det_ev)[:140],
            })
        cross_reads = sum(int(x["readCount"]) for x in accessed_ws_items)
        cross_writes = sum(int(x["writeCount"]) for x in accessed_ws_items)
        sb_mode = "extended" if (accessed_ws_items or bypass_cnt > 0 or any(cd == "~" for cd in conn_disp)) else ("multi_workspace" if len(selected_ws_items) > 1 else "workspace")
        ic = dist["issueCounts"]
        permissions_summary = {
            "sandboxMode": sb_mode,
            "connectedFolders": conn_disp,
            "guardHookCount": len(cfg_hooks),
            "guardHooks": hook_names,
            "crossWorkspaceReads": cross_reads,
            "crossWorkspaceWrites": cross_writes,
            "networkCount": len(net_steps),
            "networkSteps": sorted(net_steps),
            "bypassCount": bypass_cnt,
            "approvalCount": len(app_steps),
            "approvalSteps": sorted(app_steps),
            "blockedCount": max(int(ic.get("permission") or 0), len(blk_steps)),
            "blockedSteps": sorted(blk_steps),
            "events": perm_events_out[:24],
        }

        g_b = gb.get("tokenBudget") if isinstance(gb.get("tokenBudget"), dict) else {}
        proj_ws = ([matched_ws, *(w for w in workspaces if w["id"] != matched_ws["id"] and matched_ws.get("projectName") and str(w.get("projectName") or "").strip() == str(matched_ws.get("projectName") or "").strip())] if matched_ws else [])
        cr = int(g_b.get("rulesTokens") or 0) + sum(int((w.get("tokenBudget") or {}).get("rulesTokens") or 0) for w in proj_ws)
        cs_preload = int(g_b.get("skillsTokens") or 0) + sum(int((w.get("tokenBudget") or {}).get("skillsTokens") or 0) for w in proj_ws)
        cs_invoked = 0
        seen_inv_paths: Set[str] = set()
        for aw_it in awakened:
            if aw_it.get("triggerKind") == "invoked" and (aw_p := str(aw_it.get("path") or "").strip()):
                if aw_p not in seen_inv_paths:
                    seen_inv_paths.add(aw_p)
                    aw_path_obj = pathlib.Path(aw_p)
                    body_est = estimate_tokens(aw_path_obj)
                    pre_est = estimate_skill_preload_tokens(str(aw_it.get("name") or aw_path_obj.parent.name), "")
                    cs_invoked += max(0, body_est - pre_est)
        cs = cs_preload + cs_invoked
        cm = int(g_b.get("mcpTokens") or 0)
        ct = cr + cs + cm
        vp = [*([f"{ic['error']} unresolved error(s)"] if ic["error"] else []), *([f"{ic['timeout']} slow/timeout spike(s)"] if ic["timeout"] else []), *([f"{ic['permission']} rule/permission block(s)"] if ic["permission"] else [])]
        if vp:
            verdict = " · ".join(vp)
        elif final_s.get("status") == "unknown":
            verdict = "Activity unverified"
        elif final_s.get("status") == "running":
            verdict = f"Live run active ({len(roster)} member(s))"
        else:
            verdict = f"Clean run · {len(dist['filesModified'])} file(s) changed"

        model_usage = [{"model": m, "steps": int(cnt)} for m, cnt in model_counts.most_common()] or [{"model": primary_model, "steps": max(1, int(final_s.get("stepCount") or 1))}]
        for item in awakened:
            if item.get("triggerKind") == "auto_injected":
                run_usage.add("rule", item["name"], "linked")
        for source in [parsed, *child_parsed.values()]:
            for server, count in (source.get("mcpCallCounts") or {}).items():
                run_usage.add("mcp", server, "call", count)
        tool_usage = [{"name": tn, "count": int(cnt)} for tn, cnt in tool_counts.most_common()]
        files_read = _aggregate_files_read(all_fr, matched_ws, self.home_dir, self.gemini_dir, invoked_sk_paths, extra_workspaces=extra_ws_nodes)
        if not skill_sequence:
            for aw_s in awakened:
                if aw_s.get("triggerKind") == "invoked":
                    skill_sequence.append({
                        "id": aw_s["id"], "name": aw_s["name"], "scope": aw_s["scope"], "scopeLabel": aw_s["scopeLabel"],
                        "origin": aw_s.get("origin") or "custom", "turnIndex": 1, "endTurnIndex": max(1, len(turns)),
                        "stepIndex": None, "path": aw_s["path"], "trigger": "invoked",
                    })
        payload = {
            **final_s, "schemaVersion": SCHEMA_VERSION, "primaryModel": primary_model, "modelsUsed": models_used or [primary_model],
            "runUsage": run_usage.items(),
            "runWindow": native_window([parsed, *child_parsed.values()]),
            **({"compactions": parsed["compactions"]} if "compactions" in parsed else {}),
            "modelUsage": model_usage, "toolUsage": tool_usage, "filesRead": files_read,
            "tokenStats": token_stats, "tokenBudget": {"rulesTokens": cr, "skillsTokens": cs, "mcpTokens": cm, "totalTokens": ct, "totalBudget": 40000, "totalPct": round((ct / 40000.0) * 100.0, 1)},
            "diagnosticVerdict": verdict, "awakened": awakened, "skillSequence": skill_sequence,
            "workspaceAccess": {"selected": selected_ws_items, "accessed": accessed_ws_items},
            "permissions": permissions_summary,
            "turns": turns, "roster": roster, "boardPosts": all_posts,
            "artifacts": artifacts, "filesModified": dist["filesModified"], "anomalies": dist["anomalies"],
            "cardiogram": cardiogram, "oscilloscope": oscilloscope, "equipment": equip, "equipmentCounts": eq_cnts, "deliverables": deliverables, "tmpFiles": tmp_files,
        }
        detail_ws_nodes: List[WorkspaceNode] = []
        seen_dws: Set[str] = set()
        for w_cand in ([matched_ws, *sel_ws_nodes, *accessed_ws_nodes] if matched_ws is not None else [*sel_ws_nodes, *accessed_ws_nodes]):
            if w_cand is not None:
                wfp = str(w_cand.get("fullPath") or "")
                if wfp and wfp not in seen_dws:
                    seen_dws.add(wfp)
                    detail_ws_nodes.append(w_cand)
        watched_ws_nodes = detail_ws_nodes if detail_ws_nodes else user_ws
        hook_watch_paths: List[str] = [str(hp) for hp, _ in hook_files(self.home_dir, self.gemini_dir, None)]
        for w_hk in watched_ws_nodes:
            if w_hk.get("fullPath"):
                hook_watch_paths.extend(str(hp) for hp, _ in hook_files(self.home_dir, self.gemini_dir, pathlib.Path(str(w_hk["fullPath"]))))
        brain_watch_paths: List[str] = []
        if sdir is not None:
            s_logs = sdir / ".system_generated" / "logs"
            brain_watch_paths.extend([
                str(sdir),
                str(sdir / ".system_generated"),
                str(s_logs),
                str(s_logs / "transcript.jsonl"),
                str(s_logs / "transcript_full.jsonl"),
                str(sdir / "walkthrough.md"),
                str(sdir / "implementation_plan.md"),
                str(sdir / "task.md"),
            ])
        elif is_valid_session_id(tid):
            for sub in APP_SUBDIRS:
                cand_bd = self.gemini_dir / sub / "brain" / tid
                brain_watch_paths.extend([str(cand_bd), str(cand_bd / ".system_generated" / "logs" / "transcript.jsonl")])
        if tp is not None:
            brain_watch_paths.extend([str(tp), str(tp.parent / "transcript_full.jsonl")])
        for ch in children[:MAX_CHILD_TRANSCRIPTS_TO_SCAN]:
            cid_w = str(ch.get("conversation_id") or "")
            if (cd := self._find_brain_dir(cid_w, str(ch.get("source_app") or ""))):
                c_logs = cd / ".system_generated" / "logs"
                brain_watch_paths.extend([str(cd), str(c_logs), str(c_logs / "transcript.jsonl"), str(c_logs / "transcript_full.jsonl")])
            elif is_valid_session_id(cid_w):
                for sub in APP_SUBDIRS:
                    brain_watch_paths.append(str(self.gemini_dir / sub / "brain" / cid_w))
        dw = list(dict.fromkeys([
            *self._ws_watch_paths(watched_ws_nodes),
            str(cfg.settings_path),
            *hook_watch_paths,
            str(self.home_dir / ".claude" / "skills"),
            str(self.home_dir / ".codex" / "skills"),
            *brain_watch_paths,
            *(str(f["path"]) for f in audit_f if f.get("path")),
        ]))
        dw_sigs_tup = _fast_paths_sig(dw)
        dw_sigs_mode = []
        for p_dw, m_dw, sz_dw, md_dw, rd_dw in dw_sigs_tup:
            if (m_dw, sz_dw, md_dw, rd_dw) == _ERR_STAT:
                det_had_err = True
            dw_sigs_mode.append([p_dw, m_dw, sz_dw, md_dw, rd_dw])
        if not det_had_err:
            cur_base_sig = self._snapshot_cache_sig(repo_path)
            with _STORE_CACHE_LOCK:
                if len(_SESSION_DETAIL_CACHE) >= _MAX_RESP_CACHE:
                    _SESSION_DETAIL_CACHE.clear()
                _SESSION_DETAIL_CACHE[dkey] = (cur_base_sig, time.monotonic(), dw_sigs_tup, payload if _no_copy else _lazy_deepcopy(payload))
            if eff_det_cache_home is not None:
                parse_cache_put(
                    eff_det_cache_home,
                    "session_detail_v1",
                    _DETAIL_DISK_VERSION,
                    det_disk_key,
                    cur_base_sig,
                    {
                        "dwSigs": dw_sigs_mode,
                        "payload": payload,
                    },
                )
        return payload

    def get_config_usage_telemetry(
        self,
        workspaces: Sequence[WorkspaceNode],
        known_skill_slugs: Optional[Sequence[str]] = None,
        mcp_server_aliases: Optional[Mapping[str, str]] = None,
        _no_copy: bool = False,
    ) -> Dict[str, Any]:
        known_set = {slugify_id(str(s).strip()) for s in (known_skill_slugs or ()) if str(s).strip()} | {
            str(s).strip().lower() for s in (known_skill_slugs or ()) if str(s).strip()
        }
        mcp_alias_map: Dict[str, str] = {}
        for raw_a, canon_s in (mcp_server_aliases or {}).items():
            ak, ck_s = str(raw_a or "").strip().lower(), str(canon_s or "").strip().lower()
            if ak and ck_s:
                mcp_alias_map[ak] = ck_s
        cfg = _lazy_load_settings(home_dir=self.home_dir, cli_overrides={"code_root": self.code_root})
        ws_sig = tuple((str(ws.get("id") or ""), str(ws.get("fullPath") or "")) for ws in workspaces)
        ckey = (
            str(self.home_dir),
            str(self.code_root),
            str(self.gemini_dir),
            str(self.global_agents_dir),
            ws_sig,
            tuple(cfg.local_skill_roots),
            str(cfg.store_dir),
            tuple(sorted(known_set)),
            tuple(sorted(mcp_alias_map.items())),
        )
        gem_s = str(self.gemini_dir)
        csig = (
            self._db_wal_sigs(),
            tuple(_fast_stat_sig_str(os.path.join(gem_s, s, "brain")) for s in APP_SUBDIRS),
            _fast_stat_sig_str(str(cfg.settings_path)),
            _fast_stat_sig_str(os.path.join(gem_s, "config", "skills.json")),
            _fast_stat_sig_str(os.path.join(str(self.global_agents_dir), "skills")),
        )
        with _STORE_CACHE_LOCK:
            hit = _CONFIG_TELEMETRY_CACHE.get(ckey)
        if (
            hit is not None
            and len(hit) >= 5
            and (time.monotonic() - hit[3]) < _TELEMETRY_TTL
            and hit[0] == csig
            and _verify_tel_stat_plan(hit[5] if len(hit) >= 6 else None, hit[2], self.home_dir)
        ):
            return hit[4] if _no_copy else _clone_telemetry_payload(hit[4])

        eff_cfg_home = (
            self.home_dir
            if _safe_is_dir(self.home_dir / ".agent-lens")
            else (pathlib.Path.home() if is_path_under_home(self.gemini_dir) else None)
        )
        import hashlib
        cfg_disk_key = hashlib.sha256(json.dumps(ckey, ensure_ascii=False).encode("utf-8")).hexdigest()
        if eff_cfg_home is not None:
            disk_tel = parse_cache_get(eff_cfg_home, "cfg_telemetry_v1", _TELEMETRY_DISK_VERSION, cfg_disk_key, csig)
            if isinstance(disk_tel, dict) and isinstance(disk_tel.get("watched"), list) and isinstance(disk_tel.get("payload"), dict):
                try:
                    w_paths_d = [str(e[0]) for e in disk_tel["watched"]]
                    w_sigs_d = tuple((str(e[0]), int(e[1]), int(e[2]), int(e[3]), int(e[4])) for e in disk_tel["watched"])
                    plan_d = _compile_tel_stat_plan(w_sigs_d, self.home_dir)
                    if _verify_tel_stat_plan(plan_d, w_sigs_d, self.home_dir):
                        payload_d = disk_tel["payload"]
                        with _STORE_CACHE_LOCK:
                            if len(_CONFIG_TELEMETRY_CACHE) >= _MAX_RESP_CACHE:
                                _CONFIG_TELEMETRY_CACHE.clear()
                            _CONFIG_TELEMETRY_CACHE[ckey] = (csig, w_paths_d, w_sigs_d, time.monotonic(), payload_d if _no_copy else _lazy_deepcopy(payload_d), plan_d)
                        return payload_d
                except (IndexError, TypeError, ValueError) as exc:
                    _LOG.debug("Ignoring malformed cfg_telemetry_v1 entry: %s", exc)

        tel_idx_err: List[bool] = []
        broots_p = self._discover_brain_roots()
        _, rows_by_id = self._query_db_rows(_had_err_out=tel_idx_err)
        rows_by_id.update(self._scan_fs_brain_rows(set(rows_by_id), broots_p, _had_err_out=tel_idx_err))
        tel_had_err = bool(tel_idx_err)
        root_ids, children_by_root = _group_root_children(rows_by_id)
        ws_copy = [dict(ws) for ws in workspaces]
        ws_entries = _precompute_ws_entries(ws_copy)
        local_sk_roots = discover_local_skill_root_entries(self.home_dir, self.global_agents_dir, ws_copy, gemini_dir=self.gemini_dir, settings=cfg)
        store_prefs = _dir_prefix_variants(cfg.store_dir, self.home_dir)
        gem_prefs = _dir_prefix_variants(self.gemini_dir, self.home_dir)
        global_manifest_eps = collect_manifest_skill_entrypoints(
            self.home_dir,
            self.gemini_dir,
            cfg.store_dir,
            global_agents_dir=self.global_agents_dir,
            include_global=True,
        )
        ws_prefix_cache: Dict[str, List[str]] = {}
        ws_manifest_eps_cache: Dict[str, Set[str]] = {}

        classified_roots: List[Tuple[str, Dict[str, Any], str]] = []
        has_human = False
        for rid in root_ids:
            row = rows_by_id[rid]
            skind, _ = classify_session_row(row)
            if skind == "probe":
                continue
            if skind == "human":
                has_human = True
            classified_roots.append((rid, row, skind))

        ws_stats: Dict[str, Dict[str, Any]] = {
            str(ws["id"]): {"sessionCount": 0, "runningSessionCount": 0, "lastActiveTs": 0.0}
            for ws in ws_copy
            if ws.get("id")
        }
        skill_stats: Dict[str, Dict[str, Any]] = {}
        mcp_stats: Dict[str, Dict[str, Any]] = {}
        total_sessions = 0
        running_sessions = 0
        now_ts = time.time()

        def _norm_sk(raw_s: str) -> str:
            low = raw_s.strip().lower()
            if not low:
                return ""
            if low in known_set:
                return low
            sl = slugify_id(low, fallback="")
            return sl if sl in known_set else low

        def _norm_mcp(raw_srv: str) -> str:
            low = raw_srv.strip().lower()
            if not low:
                return ""
            return mcp_alias_map.get(low) or mcp_alias_map.get(slugify_id(low, fallback="")) or low

        raw_active: List[Tuple[str, Dict[str, Any], List[Dict[str, Any]], Optional[pathlib.Path], List[Tuple[str, pathlib.Path]]]] = []
        tel_watched_paths: List[str] = []
        tp_path_list: List[str] = []
        full_path_list: List[str] = []
        gem_str = str(self.gemini_dir)
        for rid, row, skind in classified_roots:
            if has_human and skind != "human":
                continue
            children = sorted(children_by_root.get(rid, []), key=lambda c: (c["mtime"], c["agent_name"]))
            sdir = self._find_brain_dir(rid, str(row.get("source_app") or ""))
            tp: Optional[pathlib.Path] = None
            if sdir is not None:
                logs_str = os.path.join(str(sdir), ".system_generated", "logs")
                tps_str = os.path.join(logs_str, "transcript.jsonl")
                fps_str = os.path.join(logs_str, "transcript_full.jsonl")
                tp = pathlib.Path(tps_str)
                tel_watched_paths.append(tps_str)
                tel_watched_paths.append(fps_str)
                tp_path_list.append(tps_str)
                full_path_list.append(fps_str)
            elif is_valid_session_id(rid):
                for sub in APP_SUBDIRS:
                    tel_watched_paths.append(os.path.join(gem_str, sub, "brain", rid))
            cand_ch: List[Tuple[str, pathlib.Path]] = []
            for ch in children[:MAX_CHILD_TRANSCRIPTS_TO_SCAN]:
                cid = str(ch.get("conversation_id") or "")
                if cid and (cdir := self._find_brain_dir(cid, str(ch.get("source_app") or ""))):
                    clogs_str = os.path.join(str(cdir), ".system_generated", "logs")
                    ctps_str = os.path.join(clogs_str, "transcript.jsonl")
                    cfps_str = os.path.join(clogs_str, "transcript_full.jsonl")
                    ctp = pathlib.Path(ctps_str)
                    cand_ch.append((str(ch.get("agent_name") or cid[:8]), ctp))
                    tel_watched_paths.append(ctps_str)
                    tel_watched_paths.append(cfps_str)
                    tp_path_list.append(ctps_str)
                    full_path_list.append(cfps_str)
            raw_active.append((rid, row, children, tp, cand_ch))

        tel_watched_paths = list(dict.fromkeys(tel_watched_paths))
        uniq_tp_paths = list(dict.fromkeys(tp_path_list))
        uniq_full_paths = list(dict.fromkeys(full_path_list))
        tp_sigs_by_path: Dict[str, Optional[Tuple[str, int, int, int, int, int]]] = {}
        full_sigs_by_path: Dict[str, Tuple[Any, ...]] = {}
        raw_off_tel = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
        used_nat_tel_stat = False
        if (len(uniq_tp_paths) + len(uniq_full_paths)) >= 64 and not (raw_off_tel and raw_off_tel not in ("0", "false", "no")):
            try:
                from . import _native as _nat
                fn_sv = getattr(_nat, "stat_verify_batch", None)
                if callable(fn_sv):
                    all_st_paths = uniq_tp_paths + uniq_full_paths
                    got_sv = fn_sv(all_st_paths, follow_symlinks=True, realpath=True, check_readable=True, home_dir=self.home_dir)
                    if isinstance(got_sv, list) and len(got_sv) == len(all_st_paths):
                        n_tp = len(uniq_tp_paths)
                        schema_ok = True
                        for idx_t, p_t in enumerate(uniq_tp_paths):
                            g = got_sv[idx_t]
                            if g is None:
                                tp_sigs_by_path[p_t] = None
                            elif len(g) < 8:
                                schema_ok = False
                                break
                            elif int(g[3]) == -1 or int(g[5]) != 1 or int(g[7]) != 1:
                                tp_sigs_by_path[p_t] = None
                                tel_had_err = True
                            else:
                                tp_sigs_by_path[p_t] = (str(g[0]), int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[6]))
                        if schema_ok:
                            for idx_f, p_f in enumerate(uniq_full_paths):
                                g = got_sv[n_tp + idx_f]
                                if g is None:
                                    full_sigs_by_path[p_f] = ("missing", 0, 0, 0, 0, 0, 0)
                                elif len(g) < 8:
                                    schema_ok = False
                                    break
                                elif int(g[3]) == -1:
                                    full_sigs_by_path[p_f] = ("err", -1, -1, -1, -1, -1, 0)
                                else:
                                    full_sigs_by_path[p_f] = (str(g[0]), int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[6]), int(g[7]))
                        if schema_ok:
                            used_nat_tel_stat = True
                        else:
                            tp_sigs_by_path.clear()
                            full_sigs_by_path.clear()
            except Exception as exc:
                _LOG.debug("Native stat_verify_batch(realpath=True, check_readable=True) in telemetry fallback: %s", exc)
                tp_sigs_by_path.clear()
                full_sigs_by_path.clear()
        if not used_nat_tel_stat:
            for p_t in uniq_tp_paths:
                rsig_t = _readable_file_stat_sig(pathlib.Path(p_t))
                tp_sigs_by_path[p_t] = rsig_t
                if rsig_t is None and os.path.lexists(p_t):
                    tel_had_err = True
            for p_f in uniq_full_paths:
                full_sigs_by_path[p_f] = _optional_file_stat_sig(pathlib.Path(p_f))
        active_roots: List[Tuple[str, Dict[str, Any], List[Dict[str, Any]], Optional[str], List[Tuple[str, str]]]] = []
        all_tel_targets: Dict[Tuple[str, bool], Tuple[pathlib.Path, Tuple[str, int, int, int, int, int], Tuple[Any, ...], Tuple[Any, ...], str]] = {}
        for rid, row, children, tp, cand_ch in raw_active:
            valid_real_tp: Optional[str] = None
            if tp is not None and (tp_sig := tp_sigs_by_path.get(str(tp))) is not None:
                real_tp = tp_sig[0]
                valid_real_tp = real_tp
                full_sig = full_sigs_by_path[str(tp.parent / "transcript_full.jsonl")]
                t_sig = (tp_sig, full_sig)
                all_tel_targets.setdefault((real_tp, False), (tp, tp_sig, full_sig, t_sig, f"{real_tp}|child=0"))
            ch_tps: List[Tuple[str, str]] = []
            for cname, ctp in cand_ch:
                if (ctp_sig := tp_sigs_by_path.get(str(ctp))) is not None:
                    real_ctp = ctp_sig[0]
                    ch_tps.append((cname, real_ctp))
                    cfull_sig = full_sigs_by_path[str(ctp.parent / "transcript_full.jsonl")]
                    ct_sig = (ctp_sig, cfull_sig)
                    all_tel_targets.setdefault((real_ctp, True), (ctp, ctp_sig, cfull_sig, ct_sig, f"{real_ctp}|child=1"))
            active_roots.append((rid, row, children, valid_real_tp, ch_tps))

        tel_by_target: Dict[Tuple[str, bool], Dict[str, Any]] = {}
        disk_lookup_reqs: List[Tuple[Tuple[str, bool], str, Any, Tuple[Any, ...]]] = []
        eff_tel_cache_home: Optional[pathlib.Path] = None
        with _STORE_CACHE_LOCK:
            for tk, (_p, tp_sig, full_sig, t_sig, dkey) in all_tel_targets.items():
                mem_key = (tk[0], tk[1], "v11-tel")
                mhit = _PARSED_TRANSCRIPT_CACHE.get(mem_key)
                if mhit is not None and mhit[0] == t_sig:
                    tel_by_target[tk] = mhit[1]
                else:
                    if eff_tel_cache_home is None:
                        eff_tel_cache_home = _resolve_transcript_cache_home(tk[0], cache_home=self.home_dir)
                    disk_lookup_reqs.append((tk, dkey, (tp_sig, full_sig), t_sig))

        if eff_tel_cache_home is not None and disk_lookup_reqs:
            disk_hits = _parse_cache_get_many(
                eff_tel_cache_home,
                "transcript_tel",
                "v11",
                [(dkey, dsig) for _, dkey, dsig, _ in disk_lookup_reqs],
            )
            if disk_hits:
                with _STORE_CACHE_LOCK:
                    for tk, dkey, _dsig, t_sig in disk_lookup_reqs:
                        raw_h = disk_hits.get(dkey)
                        if raw_h is not None and (restored := _deserialize_transcript_tel(raw_h)) is not None:
                            tel_by_target[tk] = restored
                            if len(_PARSED_TRANSCRIPT_CACHE) >= _MAX_TRANSCRIPT_CACHE:
                                for ok in list(_PARSED_TRANSCRIPT_CACHE)[: _MAX_TRANSCRIPT_CACHE // 4]:
                                    _PARSED_TRANSCRIPT_CACHE.pop(ok, None)
                            _PARSED_TRANSCRIPT_CACHE[(tk[0], tk[1], "v11-tel")] = (t_sig, restored)

        missing_targets = [tk for tk in all_tel_targets if tk not in tel_by_target]
        batch_puts: List[Tuple[str, Any, Any]] = []
        if missing_targets:
            native_reqs = [
                {
                    "key": all_tel_targets[tk][4],
                    "path": str(all_tel_targets[tk][0]),
                    "full_path": str(all_tel_targets[tk][0].parent / "transcript_full.jsonl"),
                    "is_child": bool(tk[1]),
                }
                for tk in missing_targets
            ]
            native_out = _try_native_scan_transcripts_lite(self.home_dir, native_reqs)
            if native_out:
                with _STORE_CACHE_LOCK:
                    for tk in missing_targets:
                        _tp, tp_sig, full_sig, t_sig, dkey = all_tel_targets[tk]
                        raw_n = native_out.get(dkey)
                        if raw_n is not None and (restored_n := _deserialize_transcript_tel(raw_n)) is not None:
                            tel_by_target[tk] = restored_n
                            if not raw_n.get("approx") and not raw_n.get("malformed"):
                                if len(_PARSED_TRANSCRIPT_CACHE) >= _MAX_TRANSCRIPT_CACHE:
                                    for ok in list(_PARSED_TRANSCRIPT_CACHE)[: _MAX_TRANSCRIPT_CACHE // 4]:
                                        _PARSED_TRANSCRIPT_CACHE.pop(ok, None)
                                _PARSED_TRANSCRIPT_CACHE[(tk[0], tk[1], "v11-tel")] = (t_sig, restored_n)
                                if eff_tel_cache_home is not None:
                                    batch_puts.append((dkey, (tp_sig, full_sig), raw_n))
                            else:
                                tel_had_err = True
            for tk in missing_targets:
                if tk in tel_by_target:
                    continue
                tp_m, tp_sig, full_sig, t_sig, dkey = all_tel_targets[tk]
                m_diag: List[str] = []
                # Parse via exact state machine; suppress per-file disk commit so we can batch-put once
                res_m = parse_transcript_file(tp_m, is_child=tk[1], lite_telemetry=True, cache_home=pathlib.Path("/nonexistent"), _diag_out=m_diag)
                tel_by_target[tk] = res_m
                if m_diag:
                    tel_had_err = True
                elif eff_tel_cache_home is not None:
                    batch_puts.append((dkey, (tp_sig, full_sig), _serialize_transcript_tel(res_m)))
            if eff_tel_cache_home is not None and batch_puts:
                _parse_cache_put_many(eff_tel_cache_home, "transcript_tel", "v11", batch_puts)

        match_ws_memo: Dict[Tuple[str, ...], List[WorkspaceNode]] = {}
        single_uri_ws_memo: Dict[str, Optional[WorkspaceNode]] = {}

        def _match_ws_cached(uris: Sequence[str]) -> List[WorkspaceNode]:
            uk = tuple(uris)
            if not uk:
                return []
            hit_w = match_ws_memo.get(uk)
            if hit_w is not None:
                return hit_w
            res_w, _, _ = _match_all_workspaces(uk, ws_copy, _ws_entries=ws_entries, _uri_ws_memo=single_uri_ws_memo)
            match_ws_memo[uk] = res_w
            return res_w

        for rid, row, children, valid_real_tp, ch_tps in active_roots:
            eff_m = max([float(row.get("mtime") or 0.0), *(float(c.get("mtime") or 0.0) for c in children)])
            cnames = {c["agent_name"].lower() for c in children if c["agent_name"]}
            is_swarm = (
                any(c.get("is_swarm_worker") for c in children)
                or bool(row.get("fs_has_swarm"))
                or "/swarm" in str(row.get("preview") or "").lower()
                or "monitor" in cnames
                or "verifier" in cnames
                or len(cnames - {"browser", "subagent", "explore", "research"}) >= 2
            )
            standing = is_swarm and bool(children) and any(not c.get("killed") for c in children) and eff_m > 0 and 0.0 <= (now_ts - eff_m) < 1800.0
            is_run = group_status(row, children, standing) == "running"

            parsed = tel_by_target.get((valid_real_tp, False)) if valid_real_tp is not None else None

            matched_ws = _match_ws_cached(row.get("workspace_uris") or ())
            if not matched_ws and parsed is not None:
                p_hints = list(dict.fromkeys([*(parsed.get("workspaceHints") or []), *(parsed.get("toolPathHints") or [])]))
                if p_hints:
                    matched_ws = _match_ws_cached(p_hints)
            matched_wids = [str(w["id"]) for w in matched_ws if w.get("id")]

            total_sessions += 1
            if is_run:
                running_sessions += 1
            for wid in matched_wids:
                wst = ws_stats.setdefault(wid, {"sessionCount": 0, "runningSessionCount": 0, "lastActiveTs": 0.0})
                wst["sessionCount"] += 1
                if is_run:
                    wst["runningSessionCount"] += 1
                wst["lastActiveTs"] = max(float(wst["lastActiveTs"]), eff_m)

            child_objs: List[Dict[str, Any]] = []
            for _cname, real_ctp in ch_tps:
                c_res = tel_by_target.get((real_ctp, True))
                if c_res is not None:
                    child_objs.append(c_res)

            sess_ws_prefs: List[str] = []
            sess_manifest_eps: Set[str] = global_manifest_eps
            if matched_ws:
                extra_eps: Set[str] = set()
                for w in matched_ws:
                    fp = str(w.get("fullPath") or "")
                    if not fp:
                        continue
                    prefs = ws_prefix_cache.get(fp)
                    if prefs is None:
                        prefs = list(_dir_prefix_variants(pathlib.Path(fp), self.home_dir))
                        ws_prefix_cache[fp] = prefs
                    sess_ws_prefs.extend(prefs)
                    weps = ws_manifest_eps_cache.get(fp)
                    if weps is None:
                        weps = collect_manifest_skill_entrypoints(
                            self.home_dir,
                            self.gemini_dir,
                            cfg.store_dir,
                            (w,),
                            global_agents_dir=self.global_agents_dir,
                            include_global=False,
                        )
                        ws_manifest_eps_cache[fp] = weps
                    if weps:
                        extra_eps.update(weps)
                if extra_eps:
                    sess_manifest_eps = global_manifest_eps | extra_eps
            sess_edited_cache: Optional[Set[str]] = None

            def _get_sess_edited() -> Set[str]:
                nonlocal sess_edited_cache
                if sess_edited_cache is None:
                    sess_edited_cache = collect_edited_path_variants([parsed, *child_objs], self.home_dir) if local_sk_roots else set()
                return sess_edited_cache

            sess_sk_calls: Counter[str] = Counter()
            sess_sk_ts: Dict[str, float] = {}
            sess_mcp_calls: Counter[str] = Counter()

            def _ingest_parsed(p_obj: Optional[Mapping[str, Any]]) -> None:
                if p_obj is None:
                    return
                for sr in p_obj.get("skillReads") or ():
                    if str(sr.get("prefix") or "") == "system":
                        continue
                    if (
                        local_sk_roots
                        and str(sr.get("tool") or "") in ("read_file", "view_file", "view_file_outline", "load_file")
                        and not bool(sr.get("isSkillFile"))
                        and is_bare_skill_source_read(
                            sr,
                            local_skill_roots=local_sk_roots,
                            manifest_entrypoints=sess_manifest_eps,
                            session_ws_prefixes=sess_ws_prefs,
                            edited_paths=None,
                            edited_paths_getter=_get_sess_edited,
                            home_dir=self.home_dir,
                            store_prefixes=store_prefs,
                            gemini_prefixes=gem_prefs,
                        )
                    ):
                        continue
                    raw_slug = str(sr.get("slug") or "").strip()
                    if not raw_slug and sr.get("path"):
                        fp_s = str(sr["path"]).replace("\\", "/")
                        raw_slug = pathlib.Path(fp_s).parent.name or pathlib.Path(fp_s).stem
                    sk_key = _norm_sk(raw_slug)
                    if not sk_key:
                        continue
                    sess_sk_calls[sk_key] += 1
                    sr_ts = float(sr["ts"]) if isinstance(sr.get("ts"), (int, float)) else eff_m
                    sess_sk_ts[sk_key] = max(sess_sk_ts.get(sk_key, 0.0), sr_ts)
                if known_set:
                    seen_pm: Set[str] = set()
                    for pm_tok, pm_ts in p_obj.get("promptMentions") or ():
                        sk_key = _norm_sk(str(pm_tok))
                        if sk_key in known_set and sk_key not in seen_pm:
                            seen_pm.add(sk_key)
                            if sess_sk_calls[sk_key] == 0:
                                sess_sk_calls[sk_key] += 1
                            t_val = float(pm_ts) if isinstance(pm_ts, (int, float)) else eff_m
                            sess_sk_ts[sk_key] = max(sess_sk_ts.get(sk_key, 0.0), t_val)
                mcp_cnts = p_obj.get("mcpCallCounts")
                if isinstance(mcp_cnts, Mapping) and mcp_cnts:
                    for srv, cnt in mcp_cnts.items():
                        if (canon_m := _norm_mcp(str(srv))) and int(cnt) > 0:
                            sess_mcp_calls[canon_m] += int(cnt)
                else:
                    for srv in p_obj.get("mcpInvocations") or ():
                        if (canon_m := _norm_mcp(str(srv))):
                            sess_mcp_calls[canon_m] += 1
                t_pref = p_obj.get("toolPrefixes")
                if isinstance(t_pref, Mapping) and mcp_alias_map:
                    for pref_k, cnt in t_pref.items():
                        pk = str(pref_k or "").strip().lower()
                        canon_m = mcp_alias_map.get(pk) or mcp_alias_map.get(slugify_id(pk, fallback=""))
                        if canon_m and int(cnt) > 0:
                            sess_mcp_calls[canon_m] += int(cnt)

            _ingest_parsed(parsed)
            for c_obj in child_objs:
                _ingest_parsed(c_obj)

            for sk_key, call_cnt in sess_sk_calls.items():
                rec = skill_stats.setdefault(sk_key, {"globalSessions": 0, "globalCalls": 0, "lastUsedTs": 0.0, "byWorkspace": {}})
                t_used = max(sess_sk_ts.get(sk_key, 0.0), eff_m)
                rec["globalSessions"] += 1
                rec["globalCalls"] += int(call_cnt)
                rec["lastUsedTs"] = max(float(rec["lastUsedTs"]), t_used)
                for wid in matched_wids:
                    bw = rec["byWorkspace"].setdefault(wid, {"sessions": 0, "calls": 0, "lastUsedTs": 0.0})
                    bw["sessions"] += 1
                    bw["calls"] += int(call_cnt)
                    bw["lastUsedTs"] = max(float(bw["lastUsedTs"]), t_used)

            for srv_key, call_cnt in sess_mcp_calls.items():
                mrec = mcp_stats.setdefault(srv_key, {"globalSessions": 0, "globalCalls": 0, "lastUsedTs": 0.0, "byWorkspace": {}})
                mrec["globalSessions"] += 1
                mrec["globalCalls"] += int(call_cnt)
                mrec["lastUsedTs"] = max(float(mrec["lastUsedTs"]), eff_m)
                for wid in matched_wids:
                    bw = mrec["byWorkspace"].setdefault(wid, {"sessions": 0, "calls": 0, "lastUsedTs": 0.0})
                    bw["sessions"] += 1
                    bw["calls"] += int(call_cnt)
                    bw["lastUsedTs"] = max(float(bw["lastUsedTs"]), eff_m)

        def _fmt_entity_map(raw_map: Mapping[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
            return {
                k: {
                    "globalSessions": int(v["globalSessions"]),
                    "globalCalls": int(v["globalCalls"]),
                    "lastUsedIso": ts_to_iso(float(v["lastUsedTs"])) if float(v["lastUsedTs"]) > 0 else "",
                    "byWorkspace": {
                        wid: {
                            "sessions": int(wv["sessions"]),
                            "calls": int(wv["calls"]),
                            "lastUsedIso": ts_to_iso(float(wv["lastUsedTs"])) if float(wv["lastUsedTs"]) > 0 else "",
                        }
                        for wid, wv in v["byWorkspace"].items()
                    },
                }
                for k, v in raw_map.items()
            }

        telemetry = {
            "totalSessions": total_sessions,
            "runningSessions": running_sessions,
            "workspaces": {
                wid: {
                    "sessionCount": int(st["sessionCount"]),
                    "runningSessionCount": int(st["runningSessionCount"]),
                    "lastActiveIso": ts_to_iso(float(st["lastActiveTs"])) if float(st["lastActiveTs"]) > 0 else "",
                }
                for wid, st in ws_stats.items()
            },
            "skills": _fmt_entity_map(skill_stats),
            "mcp": _fmt_entity_map(mcp_stats),
        }
        tel_watched_sigs = _fast_paths_sig(tel_watched_paths, home_dir=self.home_dir)
        cur_csig = (
            self._db_wal_sigs(),
            tuple(_fast_stat_sig(self.gemini_dir / s / "brain") for s in APP_SUBDIRS),
            _fast_stat_sig(cfg.settings_path),
            _fast_stat_sig(self.gemini_dir / "config" / "skills.json"),
            _fast_stat_sig(self.global_agents_dir / "skills"),
        )
        if cur_csig != csig or any(row_w[1:] == _ERR_STAT for row_w in tel_watched_sigs):
            tel_had_err = True
        if not tel_had_err:
            stat_plan = _compile_tel_stat_plan(tel_watched_sigs, self.home_dir)
            with _STORE_CACHE_LOCK:
                if len(_CONFIG_TELEMETRY_CACHE) >= _MAX_RESP_CACHE:
                    _CONFIG_TELEMETRY_CACHE.clear()
                _CONFIG_TELEMETRY_CACHE[ckey] = (csig, tel_watched_paths, tel_watched_sigs, time.monotonic(), _lazy_deepcopy(telemetry), stat_plan)
            if eff_cfg_home is not None:
                parse_cache_put(
                    eff_cfg_home,
                    "cfg_telemetry_v1",
                    _TELEMETRY_DISK_VERSION,
                    cfg_disk_key,
                    csig,
                    {
                        "watched": [[r[0], r[1], r[2], r[3], r[4]] for r in tel_watched_sigs],
                        "payload": telemetry,
                    },
                )
        return telemetry


def build_snapshot(home_dir: Optional[pathlib.Path] = None, code_root: Optional[pathlib.Path] = None, global_agents_dir: Optional[pathlib.Path] = None, gemini_dir: Optional[pathlib.Path] = None, limit: Optional[int] = None, include_system: bool = False) -> Dict[str, Any]:
    return SessionStore(home_dir=home_dir, code_root=code_root, global_agents_dir=global_agents_dir, gemini_dir=gemini_dir).get_snapshot(limit=limit, include_system=include_system)
