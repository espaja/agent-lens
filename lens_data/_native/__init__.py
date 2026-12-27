"""Zero-dependency read-only C11 acceleration bindings for Backread.

Packaging & safety invariants:
- NEVER writes build artifacts inside `lens_data/` or anywhere in the repository.
- Builds ONLY into an existing `<home>/.agent-lens/native/libbackread_fast_<sha12>.dylib`
  (or an explicit existing `BACKREAD_NATIVE_DIR` outside the repository).
- Follows the exact opt-in rule of `parse_cache`: if `<home>/.agent-lens` does not
  exist, creates ZERO directories/files and returns `None`.
- Disabled completely (returns `None`, creates ZERO files) when `mock_only=True`,
  `AGENT_LENS_NO_NATIVE=1`, or `AGENT_LENS_MOCK_ONLY=1`.
- On macOS (`darwin`), NEVER invokes `/usr/bin/cc` or `shutil.which("cc")`. Probes
  non-interactively via `/usr/bin/xcode-select -p` and verifies the real `clang`
  binary exists and is executable.
- `load_native()` ONLY loads an already-built shared library and NEVER compiles on
  a request path. Use `ensure_native_build_async()` or `python3 -m lens_data._native --build`.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ..schema import display_path, scrub_sensitive_text

_LOG = logging.getLogger(__name__)

_EXPECTED_ABI_VERSION = 1
_PKG_DIR = pathlib.Path(__file__).resolve().parent
_LENS_DATA_DIR = _PKG_DIR.parent
_C_SOURCE_PATH = _PKG_DIR / "backread_fast.c"

_LIB_EXT = ".dylib" if sys.platform == "darwin" else ".so"

_LOAD_LOCK = threading.Lock()
_LOADED_LIBS: Dict[str, ctypes.CDLL] = {}
_BUILD_LOCK = threading.Lock()
_BUILD_STARTED_DIRS: set[str] = set()
_LAST_BUILD_RESULT: Optional[Dict[str, Any]] = None

_CODEX_ROLLOUT_UUID_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_WS_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _compute_source_sha12() -> str:
    try:
        data = _C_SOURCE_PATH.read_bytes()
    except OSError:
        return "000000000000"
    return hashlib.sha256(data).hexdigest()[:12]


_SOURCE_SHA12 = _compute_source_sha12()


def _env_truthy(name: str) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return bool(raw and raw not in ("0", "false", "no"))


def _native_disabled(*, mock_only: bool = False) -> bool:
    return bool(mock_only or _env_truthy("AGENT_LENS_NO_NATIVE") or _env_truthy("AGENT_LENS_MOCK_ONLY"))


def _is_inside_lens_data(path: pathlib.Path) -> bool:
    try:
        target = os.path.realpath(str(path)).rstrip(os.sep)
        pkg_root = os.path.realpath(str(_LENS_DATA_DIR)).rstrip(os.sep)
        return target == pkg_root or target.startswith(pkg_root + os.sep)
    except OSError:
        return True


def _resolve_native_dir(home_dir: Optional[pathlib.Path] = None) -> Optional[pathlib.Path]:
    """Return `<home>/.agent-lens/native` ONLY if `<home>/.agent-lens` already exists (or existing BACKREAD_NATIVE_DIR)."""
    override = os.environ.get("BACKREAD_NATIVE_DIR", "").strip()
    if override:
        try:
            cand = pathlib.Path(override).expanduser()
            if cand.is_symlink() or not cand.is_dir():
                return None
            if _is_inside_lens_data(cand):
                _LOG.debug("Refusing BACKREAD_NATIVE_DIR inside lens_data: %s", cand)
                return None
            return cand
        except OSError:
            return None

    try:
        base = pathlib.Path(home_dir).expanduser() if home_dir is not None else pathlib.Path.home()
        agent_lens_dir = base / ".agent-lens"
        if agent_lens_dir.is_symlink() or not agent_lens_dir.is_dir():
            return None
        native_dir = agent_lens_dir / "native"
        if native_dir.is_symlink():
            return None
        if _is_inside_lens_data(native_dir):
            return None
        return native_dir
    except OSError:
        return None


def _target_lib_path(native_dir: pathlib.Path) -> pathlib.Path:
    return native_dir / f"libbackread_fast_{_SOURCE_SHA12}{_LIB_EXT}"


def _find_c_compiler() -> Optional[Tuple[str, Optional[str]]]:
    """Probe C11 compiler (+ macOS SDK sysroot) non-interactively.

    NEVER invokes `/usr/bin/cc`, `/usr/bin/clang`, or `/usr/bin/xcrun` shims on macOS.
    Returns `(compiler_path, sdk_root_or_none)` or `None`.
    """
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["/usr/bin/xcode-select", "-p"],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        dev_str = (proc.stdout or "").strip()
        if not dev_str:
            return None
        dev_dir = pathlib.Path(dev_str)
        if not dev_dir.is_dir():
            return None
        compiler: Optional[str] = None
        for rel in (
            pathlib.Path("usr") / "bin" / "clang",
            pathlib.Path("Toolchains") / "XcodeDefault.xctoolchain" / "usr" / "bin" / "clang",
        ):
            cand = dev_dir / rel
            if cand.is_file() and os.access(str(cand), os.X_OK):
                compiler = str(cand)
                break
        if compiler is None:
            return None

        sdk_root: Optional[str] = None
        sdk_candidates = [
            dev_dir / "SDKs" / "MacOSX.sdk",
            dev_dir / "Platforms" / "MacOSX.platform" / "Developer" / "SDKs" / "MacOSX.sdk",
        ]
        env_sdk = os.environ.get("SDKROOT", "").strip()
        if env_sdk:
            sdk_candidates.append(pathlib.Path(env_sdk))
        for sc in sdk_candidates:
            try:
                if sc.is_dir() and (sc / "usr" / "include" / "stdlib.h").is_file():
                    sdk_root = str(sc)
                    break
            except OSError:
                continue
        return compiler, sdk_root

    for name in ("clang", "gcc"):
        found = shutil.which(name)
        if found and os.access(found, os.X_OK):
            return found, None
    return None


def _bind_cdll(lib: ctypes.CDLL) -> Optional[ctypes.CDLL]:
    try:
        lib.br_abi_version.argtypes = []
        lib.br_abi_version.restype = ctypes.c_int
        if int(lib.br_abi_version()) != _EXPECTED_ABI_VERSION:
            return None

        lib.br_free.argtypes = [ctypes.c_void_p]
        lib.br_free.restype = None

        lib.br_scan_usage_files.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        lib.br_scan_usage_files.restype = ctypes.c_int

        lib.br_scan_transcripts_lite.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        lib.br_scan_transcripts_lite.restype = ctypes.c_int

        lib.br_extract_messages_batch.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        lib.br_extract_messages_batch.restype = ctypes.c_int

        lib.br_scandir_stat_batch.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        lib.br_scandir_stat_batch.restype = ctypes.c_int

        lib.br_stat_verify_batch.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        lib.br_stat_verify_batch.restype = ctypes.c_int

        lib.backread_verify_stat_sigs_bin.argtypes = [
            ctypes.POINTER(ctypes.c_char_p),
            ctypes.POINTER(ctypes.c_int64),
            ctypes.POINTER(ctypes.c_int64),
            ctypes.POINTER(ctypes.c_int64),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int8),
            ctypes.c_int32,
            ctypes.c_uint32,
        ]
        lib.backread_verify_stat_sigs_bin.restype = ctypes.c_int

        lib.br_scan_external_heads_batch.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        lib.br_scan_external_heads_batch.restype = ctypes.c_int

        lib.br_filter_activity_tails_batch.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        lib.br_filter_activity_tails_batch.restype = ctypes.c_int
        return lib
    except (AttributeError, OSError, ValueError) as exc:
        _LOG.debug("Failed to bind native symbols: %s", exc)
        return None


def load_native(
    home_dir: Optional[pathlib.Path] = None,
    *,
    mock_only: bool = False,
) -> Optional[ctypes.CDLL]:
    """Load an ALREADY-BUILT native library. Never compiles and never creates files."""
    if _native_disabled(mock_only=mock_only):
        return None
    native_dir = _resolve_native_dir(home_dir)
    if native_dir is None:
        return None
    lib_path = _target_lib_path(native_dir)
    try:
        if lib_path.is_symlink() or not lib_path.is_file():
            return None
        real_path = os.path.realpath(str(lib_path))
    except OSError:
        return None

    with _LOAD_LOCK:
        cached = _LOADED_LIBS.get(real_path)
        if cached is not None:
            return cached
        try:
            cdll = ctypes.CDLL(real_path)
        except OSError as exc:
            _LOG.debug("Failed to dlopen %s: %s", real_path, exc)
            return None
        bound = _bind_cdll(cdll)
        if bound is None:
            return None
        _LOADED_LIBS[real_path] = bound
        return bound


def is_native_available(
    home_dir: Optional[pathlib.Path] = None,
    *,
    mock_only: bool = False,
) -> bool:
    return load_native(home_dir, mock_only=mock_only) is not None


def _prune_old_libs(native_dir: pathlib.Path, keep_name: str) -> None:
    try:
        for ent in native_dir.iterdir():
            name = ent.name
            if name == keep_name:
                continue
            if name.startswith("libbackread_fast_") and name.endswith(_LIB_EXT) and not ent.is_symlink():
                try:
                    ent.unlink()
                except OSError:
                    continue
    except OSError:
        return


def build_native(
    home_dir: Optional[pathlib.Path] = None,
    *,
    mock_only: bool = False,
    force: bool = False,
    low_priority: bool = False,
) -> Optional[Dict[str, Any]]:
    """Compile `backread_fast.c` atomically into `<home>/.agent-lens/native/`.

    Returns metadata dict on success, or `None` if disabled, `.agent-lens` does
    not exist, CLT/clang is unavailable, or compilation fails.
    """
    global _LAST_BUILD_RESULT
    if _native_disabled(mock_only=mock_only):
        return None
    if not _C_SOURCE_PATH.is_file():
        return None
    native_dir = _resolve_native_dir(home_dir)
    if native_dir is None:
        return None

    target = _target_lib_path(native_dir)
    if not force and not target.is_symlink() and target.is_file():
        if load_native(home_dir, mock_only=False) is not None:
            info = {
                "path": str(target),
                "cached": True,
                "compileMs": 0.0,
                "sha": _SOURCE_SHA12,
                "abiVersion": _EXPECTED_ABI_VERSION,
            }
            _LAST_BUILD_RESULT = info
            return info

    probe = _find_c_compiler()
    if probe is None:
        return None
    compiler, sdk_root = probe

    try:
        native_dir.mkdir(mode=0o700, parents=False, exist_ok=True)
    except OSError as exc:
        _LOG.debug("Could not create native dir %s: %s", native_dir, exc)
        return None

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".libbackread_fast_{_SOURCE_SHA12}_",
        suffix=f".tmp{_LIB_EXT}",
        dir=str(native_dir),
    )
    os.close(fd)

    cmd: List[str] = []
    if low_priority and os.access("/usr/bin/nice", os.X_OK):
        cmd.extend(["/usr/bin/nice", "-n", "10"])

    if sys.platform == "darwin":
        cmd.append(compiler)
        if sdk_root:
            cmd.extend(["-isysroot", sdk_root])
        cmd.extend([
            "-O3",
            "-std=c11",
            "-dynamiclib",
            "-fPIC",
            "-Wall",
            "-Wextra",
            "-Wno-unused-function",
            "-lpthread",
            str(_C_SOURCE_PATH),
            "-o",
            tmp_name,
        ])
    else:
        cmd.extend([
            compiler,
            "-O3",
            "-std=c11",
            "-shared",
            "-fPIC",
            "-Wall",
            "-Wextra",
            "-Wno-unused-function",
            str(_C_SOURCE_PATH),
            "-o",
            tmp_name,
            "-lpthread",
            "-lm",
        ])

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0:
            _LOG.debug("Native build failed (rc=%d): %s", proc.returncode, (proc.stderr or "")[:400])
            try:
                os.unlink(tmp_name)
            except OSError as rm_exc:
                _LOG.debug("Cleanup failed for temp native lib %s: %s", tmp_name, rm_exc)
            return None
        os.chmod(tmp_name, 0o755)
        os.replace(tmp_name, str(target))
    except (OSError, subprocess.SubprocessError) as exc:
        _LOG.debug("Native build exception: %s", exc)
        try:
            os.unlink(tmp_name)
        except OSError as rm_exc:
            _LOG.debug("Cleanup failed for temp native lib %s: %s", tmp_name, rm_exc)
        return None

    _prune_old_libs(native_dir, target.name)

    # Clear cached handle if force rebuilt and verify load
    real_target = os.path.realpath(str(target))
    with _LOAD_LOCK:
        _LOADED_LIBS.pop(real_target, None)
    if load_native(home_dir, mock_only=False) is None:
        return None

    info = {
        "path": str(target),
        "cached": False,
        "compileMs": round(elapsed_ms, 1),
        "sha": _SOURCE_SHA12,
        "abiVersion": _EXPECTED_ABI_VERSION,
        "compiler": compiler,
    }
    _LAST_BUILD_RESULT = info
    return info


def ensure_native_build_async(
    home_dir: Optional[pathlib.Path] = None,
    *,
    mock_only: bool = False,
) -> bool:
    """Kick off at most one low-priority daemon thread to compile the native library."""
    if _native_disabled(mock_only=mock_only):
        return False
    if load_native(home_dir, mock_only=mock_only) is not None:
        return True
    native_dir = _resolve_native_dir(home_dir)
    if native_dir is None:
        return False
    dir_key = os.path.realpath(str(native_dir.parent)) + os.sep + native_dir.name

    with _BUILD_LOCK:
        if dir_key in _BUILD_STARTED_DIRS:
            return True
        _BUILD_STARTED_DIRS.add(dir_key)

    def _worker() -> None:
        try:
            build_native(home_dir, mock_only=False, force=False, low_priority=True)
        except Exception as exc:
            _LOG.debug("Background native build skipped: %s", exc)

    t = threading.Thread(target=_worker, name="backread-native-build", daemon=True)
    t.start()
    return True


def _call_json_kernel(
    lib: ctypes.CDLL,
    fn: Any,
    payload: Any,
    *,
    max_threads: Optional[int] = None,
) -> Optional[Any]:
    try:
        req_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return None
    out_ptr = ctypes.c_void_p()
    try:
        if max_threads is not None:
            rc = fn(req_bytes, int(max_threads), ctypes.byref(out_ptr))
        else:
            rc = fn(req_bytes, ctypes.byref(out_ptr))
    except OSError:
        return None
    if rc != 0 or not out_ptr.value:
        if out_ptr.value:
            lib.br_free(out_ptr)
        return None
    try:
        raw = ctypes.string_at(out_ptr.value)
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        _LOG.debug("Failed to decode native kernel JSON output: %s", exc)
        return None
    finally:
        lib.br_free(out_ptr)


# ---------------------------------------------------------------------------
# Python-side parity helpers for usage_stats (identical to usage_stats.py)
# ---------------------------------------------------------------------------

def _workspace_label_from_cwd(raw_cwd: str, home_dir: pathlib.Path) -> Tuple[str, str]:
    cleaned = (raw_cwd or "").strip().rstrip("/")
    if not cleaned:
        return "unbound", "Unbound workspace"
    norm = cleaned.replace("\\", "/")
    base = pathlib.PurePosixPath(norm).name or norm
    disp = display_path(pathlib.Path(cleaned), home_dir) if cleaned.startswith("/") else cleaned
    wid = _WS_ID_RE.sub("-", base.lower()).strip("-") or "workspace"
    return wid, scrub_sensitive_text(base if len(base) >= 2 else disp)


def _clean_title(raw: Any, max_chars: int = 84) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    m = _USER_REQ_RE.search(txt)
    if m:
        txt = m.group(1).strip()
    one = " ".join(txt.split()).strip()
    if not one or one.startswith(("<environment_context", "<permissions", "<INSTRUCTIONS", "<SYSTEM_MESSAGE")):
        return ""
    if len(one) > 2048 and "-----BEGIN " not in one[:2048]:
        end = 2048
        n_o = len(one)
        while end < n_o and end < 2560 and one[end] not in (" ", "\t", "\n", "\r", ";", "|", "&", ")", "}", "]"):
            end += 1
        one = one[:end]
    return scrub_sensitive_text(one)[:max_chars]


def _default_usage_session_id(agent: str, path_str: str) -> str:
    p = pathlib.Path(path_str)
    if agent == "claude":
        return f"claude:{p.stem}"
    if agent == "codex":
        m = _CODEX_ROLLOUT_UUID_RE.match(p.stem)
        return f"codex:{m.group(1) if m else p.stem}"
    if agent == "antigravity":
        return p.parent.parent.parent.name
    if agent == "pi":
        stem = p.stem
        pi_id = stem.rsplit("_", 1)[1].strip() if "_" in stem and stem.rsplit("_", 1)[1].strip() else stem
        return f"pi:{pi_id}"
    return ""


# ---------------------------------------------------------------------------
# Public Kernel Wrappers
# ---------------------------------------------------------------------------

def scan_usage_files(
    manifest_entries: Sequence[Mapping[str, Any]],
    *,
    max_threads: int = 8,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """Scan dirty agent usage JSONL files in parallel via C11 `br_scan_usage_files`.

    Input `manifest_entries`: sequence of dicts with keys:
      - `agent`: `"codex" | "claude" | "antigravity" | "pi"` (others return `fallback: True`)
      - `path`: str | Path to file
      - `fkey`: canonical file key string
      - `start_offset`: int byte offset (0 for full scan)
      - `mtime_ms`: optional int fallback timestamp ms
      - `state`: optional prior `scanned_files` state dict

    Returns `None` when native is unavailable/disabled (caller uses pure Python),
    or a list (aligned 1-to-1 with `manifest_entries`) of dicts:
      - `{"fkey": str, "fallback": True}` for unsupported agents
      - `{"fkey": str, "fallback": False, "io_error": bool, "end_offset": int,
          "rows": List[Tuple[17]], "backfills": List[Tuple[int, str, str]], "next_state": Dict}`
    """
    if not manifest_entries:
        return []
    lib = load_native(home_dir, mock_only=mock_only)
    if lib is None:
        return None

    eff_home = pathlib.Path(home_dir).expanduser() if home_dir is not None else pathlib.Path.home()
    req_list: List[Dict[str, Any]] = []
    meta_list: List[Tuple[str, str, Dict[str, Any]]] = []

    for ent in manifest_entries:
        agent = str(ent.get("agent") or "")
        path_str = str(ent.get("path") or "")
        fkey = str(ent.get("fkey") or path_str)
        start_offset = int(ent.get("start_offset") or 0)
        mtime_ms = int(ent.get("mtime_ms") or 0)
        raw_state = dict(ent.get("state") or {})

        if not raw_state.get("session_id"):
            raw_state["session_id"] = _default_usage_session_id(agent, path_str)
        if not raw_state.get("workspace_id"):
            raw_state["workspace_id"] = "unbound"
        if not raw_state.get("workspace_label"):
            raw_state["workspace_label"] = "Unbound workspace"
        if agent == "codex" and not raw_state.get("last_model"):
            raw_state["last_model"] = "gpt-5.3-codex"
        if not raw_state.get("last_phase"):
            raw_state["last_phase"] = "idle"

        req_list.append({
            "agent": agent,
            "path": path_str,
            "fkey": fkey,
            "start_offset": start_offset,
            "mtime_ms": mtime_ms,
            "state": {
                "session_id": str(raw_state.get("session_id") or ""),
                "workspace_id": str(raw_state.get("workspace_id") or "unbound"),
                "workspace_label": str(raw_state.get("workspace_label") or "Unbound workspace"),
                "last_model": str(raw_state.get("last_model") or ""),
                "session_title": str(raw_state.get("session_title") or ""),
                "last_event_ts_ms": int(raw_state.get("last_event_ts_ms") or 0),
                "last_phase": str(raw_state.get("last_phase") or "idle"),
                "is_running_hint": int(raw_state.get("is_running_hint") or 0),
                "turn_anchor_ms": int(raw_state.get("turn_anchor_ms") or 0),
                "pending_dedup_key": str(raw_state.get("pending_dedup_key") or ""),
                "pending_start_ms": int(raw_state.get("pending_start_ms") or 0),
                "prev_tot_in": int(raw_state.get("prev_tot_in") or 0),
                "prev_tot_cr": int(raw_state.get("prev_tot_cr") or 0),
                "prev_tot_cw": int(raw_state.get("prev_tot_cw") or 0),
                "prev_tot_out": int(raw_state.get("prev_tot_out") or 0),
                "prev_tot_reas": int(raw_state.get("prev_tot_reas") or 0),
                "prev_tot_all": int(raw_state.get("prev_tot_all") or 0),
                "rate_limit_json": str(raw_state.get("rate_limit_json") or ""),
            },
        })
        meta_list.append((agent, fkey, raw_state))

    raw_out = _call_json_kernel(lib, lib.br_scan_usage_files, req_list, max_threads=max_threads)
    if not isinstance(raw_out, dict):
        return None
    files_out = raw_out.get("files")
    if not isinstance(files_out, list) or len(files_out) != len(manifest_entries):
        return None

    cwd_cache: Dict[str, Tuple[str, str]] = {}

    def _resolve_cwd(raw_cwd: str) -> Tuple[str, str]:
        hit = cwd_cache.get(raw_cwd)
        if hit is None:
            hit = _workspace_label_from_cwd(raw_cwd, eff_home)
            cwd_cache[raw_cwd] = hit
        return hit

    results: List[Dict[str, Any]] = []
    for item, (agent, fkey, prev_state) in zip(files_out, meta_list):
        if item.get("fallback"):
            results.append({"fkey": fkey, "fallback": True})
            continue

        cwds_raw = item.get("cwds") or []
        cwds_resolved = [_resolve_cwd(c) for c in cwds_raw]
        init_ws = (
            str(prev_state.get("workspace_id") or "unbound"),
            str(prev_state.get("workspace_label") or "Unbound workspace"),
        )

        st_in = item.get("state") or {}
        out_cwd_idx = int(st_in.get("cwd_idx", -1))
        final_ws_id, final_ws_label = cwds_resolved[out_cwd_idx] if 0 <= out_cwd_idx < len(cwds_resolved) else init_ws

        if "raw_title" in st_in:
            final_title = _clean_title(st_in["raw_title"])
        else:
            final_title = str(prev_state.get("session_title") or "")

        if "raw_rate_limits" in st_in and isinstance(st_in["raw_rate_limits"], dict):
            rl = st_in["raw_rate_limits"]
            rl_json = json.dumps(
                {
                    "observedAtMs": int(st_in.get("rate_limit_ts_ms") or 0),
                    "limitId": rl.get("limit_id") or "codex",
                    "limitName": rl.get("limit_name"),
                    "planType": rl.get("plan_type"),
                    "primary": rl.get("primary"),
                    "secondary": rl.get("secondary"),
                },
                ensure_ascii=False,
            )
        else:
            rl_json = str(prev_state.get("rate_limit_json") or "")

        next_state = dict(prev_state)
        next_state.update(
            {
                "session_id": str(st_in.get("session_id") or prev_state.get("session_id") or ""),
                "workspace_id": final_ws_id,
                "workspace_label": final_ws_label,
                "last_model": str(st_in.get("last_model") or ""),
                "session_title": final_title,
                "last_event_ts_ms": int(st_in.get("last_event_ts_ms") or 0),
                "last_phase": str(st_in.get("last_phase") or "idle"),
                "is_running_hint": int(st_in.get("is_running_hint") or 0),
                "turn_anchor_ms": int(st_in.get("turn_anchor_ms") or 0),
                "pending_dedup_key": str(st_in.get("pending_dedup_key") or ""),
                "pending_start_ms": int(st_in.get("pending_start_ms") or 0),
                "prev_tot_in": int(st_in.get("prev_tot_in") or 0),
                "prev_tot_cr": int(st_in.get("prev_tot_cr") or 0),
                "prev_tot_cw": int(st_in.get("prev_tot_cw") or 0),
                "prev_tot_out": int(st_in.get("prev_tot_out") or 0),
                "prev_tot_reas": int(st_in.get("prev_tot_reas") or 0),
                "prev_tot_all": int(st_in.get("prev_tot_all") or 0),
                "rate_limit_json": rl_json,
            }
        )

        tbl_models = item.get("models") or ()
        tbl_sids = item.get("sids") or ()
        tbl_provs = item.get("provs") or ()
        tbl_kinds = item.get("kinds") or ()
        n_cwds = len(cwds_resolved)
        init_ws_id, init_ws_lbl = init_ws
        rows: List[Tuple[Any, ...]] = []
        append_row = rows.append
        for r in item.get("rows") or ():
            cidx = r[4]
            if 0 <= cidx < n_cwds:
                ws_id, ws_lbl = cwds_resolved[cidx]
            else:
                ws_id, ws_lbl = init_ws_id, init_ws_lbl
            p_raw = r[13]
            append_row(
                (
                    fkey,
                    r[0],
                    r[1],
                    agent,
                    tbl_models[r[2]],
                    tbl_sids[r[3]],
                    ws_id,
                    ws_lbl,
                    r[5],
                    r[6],
                    r[7],
                    r[8],
                    r[9],
                    r[10],
                    tbl_provs[r[11]],
                    tbl_kinds[r[12]],
                    float(p_raw) if p_raw is not None else None,
                )
            )

        backfills: List[Tuple[int, str, str]] = [
            (int(bf[0]), fkey, str(bf[1])) for bf in (item.get("backfills") or ())
        ]

        results.append(
            {
                "fkey": fkey,
                "fallback": False,
                "io_error": bool(item.get("io_error")),
                "end_offset": int(item.get("end_offset") or 0),
                "rows": rows,
                "backfills": backfills,
                "next_state": next_state,
            }
        )
    return results


def scan_transcripts_lite(
    paths: Sequence[Union[str, pathlib.Path, Tuple[Union[str, pathlib.Path], bool], Mapping[str, Any]]],
    *,
    max_threads: int = 8,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[List[Optional[Dict[str, Any]]]]:
    """Scan Antigravity `transcript.jsonl` (+ sibling `transcript_full.jsonl`) in parallel.

    Each item in `paths` may be:
      - `str | Path` (defaults `is_child=False`), or
      - `(path, is_child)` 2-tuple, or
      - `{"path": path, "is_child": bool}` mapping.

    Returns `None` when native is unavailable/disabled, or a list of dicts aligned 1-to-1
    with `paths` matching `session_store._serialize_transcript_tel` plus `"ioError": bool`
    (`None` if the transcript file could not be read).
    """
    if not paths:
        return []
    lib = load_native(home_dir, mock_only=mock_only)
    if lib is None:
        return None

    req: List[Dict[str, Any]] = []
    for item in paths:
        if isinstance(item, Mapping):
            req.append({"path": str(item.get("path") or ""), "is_child": bool(item.get("is_child", False))})
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            req.append({"path": str(item[0]), "is_child": bool(item[1])})
        else:
            req.append({"path": str(item), "is_child": False})

    raw_out = _call_json_kernel(lib, lib.br_scan_transcripts_lite, req, max_threads=max_threads)
    if not isinstance(raw_out, list) or len(raw_out) != len(req):
        return None

    out: List[Optional[Dict[str, Any]]] = []
    for rec in raw_out:
        if not isinstance(rec, dict) or rec.get("missing"):
            out.append(None)
        else:
            out.append(rec)
    return out


def extract_messages_batch(
    sources: Sequence[Mapping[str, Any]],
    *,
    max_threads: int = 8,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """Extract raw pre-filtered visible JSONL messages across files in parallel via C11.

    Each item in `sources`:
      `{"id": str, "app": str, "path": str | Path, "system": bool,
        "start_offset": int (optional), "pending_final": bool (optional)}`

    Returns `None` when native is unavailable/disabled, or a list of dicts aligned 1-to-1:
      - `{"id": str, "fallback": True}` for unsupported apps or `.zst`
      - `{"id": str, "error": True}` on OSError
      - `{"id": str, "fallback": False, "error": False,
          "messages": [(role, body, stamp), ...],   # Codex may contain ("__compacted__", msg, "")
          "posts": [(role, body, stamp), ...],
          "fallbackMsgs": [(role, body, stamp), ...],
          "system": bool, "pendingFinal": bool, "malformed": int,
          "endOffset": int, "stat": (dev, ino, mtime_ns, size), "tail64Hex": str}`
    """
    if not sources:
        return []
    lib = load_native(home_dir, mock_only=mock_only)
    if lib is None:
        return None

    req: List[Dict[str, Any]] = []
    for src in sources:
        req.append({
            "id": str(src.get("id") or ""),
            "app": str(src.get("app") or ""),
            "path": str(src.get("path") or ""),
            "system": bool(src.get("system", False)),
            "start_offset": int(src.get("start_offset") or 0),
            "pending_final": bool(src.get("pending_final", False)),
        })

    raw_out = _call_json_kernel(lib, lib.br_extract_messages_batch, req, max_threads=max_threads)
    if not isinstance(raw_out, list) or len(raw_out) != len(req):
        return None

    out: List[Dict[str, Any]] = []
    for rec in raw_out:
        if rec.get("fallback"):
            out.append({"id": str(rec.get("id") or ""), "fallback": True, "error": False})
            continue
        if rec.get("error"):
            out.append({"id": str(rec.get("id") or ""), "fallback": False, "error": True})
            continue
        st = rec.get("stat") or [0, 0, 0, 0]
        out.append({
            "id": str(rec.get("id") or ""),
            "fallback": False,
            "error": False,
            "messages": [(str(m[0]), str(m[1]), str(m[2])) for m in (rec.get("messages") or ())],
            "posts": [(str(m[0]), str(m[1]), str(m[2])) for m in (rec.get("posts") or ())],
            "fallbackMsgs": [(str(m[0]), str(m[1]), str(m[2])) for m in (rec.get("fallbackMsgs") or ())],
            "system": bool(rec.get("system", False)),
            "pendingFinal": bool(rec.get("pendingFinal", False)),
            "malformed": int(rec.get("malformed") or 0),
            "endOffset": int(rec.get("endOffset") or 0),
            "stat": (int(st[0]), int(st[1]), int(st[2]), int(st[3])),
            "tail64Hex": str(rec.get("tail64Hex") or ""),
        })
    return out


def scandir_stat_batch(
    roots: Sequence[Union[str, pathlib.Path]],
    *,
    max_depth: int = -1,
    suffixes: Sequence[str] = (),
    skip_dirs: Sequence[str] = (),
    include_dirs: bool = False,
    stat_files: bool = True,
    follow_file_symlinks: bool = True,
    include_mode: bool = False,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[Dict[str, List[Tuple[Any, ...]]]]:
    """Fast recursive `d_type` / APFS `getattrlistbulk` directory walk + optional `stat()` via C11.

    Returns `None` when native is unavailable/disabled, or:
      - `include_mode=False`:
        `{"files": [(root_idx, path, dev, ino, mtime_ns, size, is_symlink), ...],
          "dirs":  [(root_idx, path, depth, dev, ino, mtime_ns), ...]}`
      - `include_mode=True`:
        `{"files": [(root_idx, path, dev, ino, mtime_ns, size, is_symlink, mode), ...],
          "dirs":  [(root_idx, path, depth, dev, ino, mtime_ns, mode), ...]}`
    """
    if not roots:
        return {"files": [], "dirs": []}
    lib = load_native(home_dir, mock_only=mock_only)
    if lib is None:
        return None

    req = {
        "roots": [str(r) for r in roots],
        "max_depth": int(max_depth),
        "suffixes": [str(s) for s in suffixes],
        "skip_dirs": [str(d) for d in skip_dirs],
        "include_dirs": bool(include_dirs),
        "stat_files": bool(stat_files),
        "follow_file_symlinks": bool(follow_file_symlinks),
        "include_mode": bool(include_mode),
    }
    raw_out = _call_json_kernel(lib, lib.br_scandir_stat_batch, req)
    if not isinstance(raw_out, dict):
        return None

    if include_mode:
        files = [
            (int(f[0]), str(f[1]), int(f[2]), int(f[3]), int(f[4]), int(f[5]), bool(f[6]), int(f[7]))
            for f in (raw_out.get("files") or ())
        ]
        dirs = [
            (int(d[0]), str(d[1]), int(d[2]), int(d[3]), int(d[4]), int(d[5]), int(d[6]))
            for d in (raw_out.get("dirs") or ())
        ]
    else:
        files = [
            (int(f[0]), str(f[1]), int(f[2]), int(f[3]), int(f[4]), int(f[5]), bool(f[6]))
            for f in (raw_out.get("files") or ())
        ]
        dirs = [
            (int(d[0]), str(d[1]), int(d[2]), int(d[3]), int(d[4]), int(d[5]))
            for d in (raw_out.get("dirs") or ())
        ]
    return {"files": files, "dirs": dirs}


def stat_verify_batch(
    paths: Sequence[Union[str, pathlib.Path]],
    *,
    follow_symlinks: bool = True,
    realpath: bool = False,
    check_readable: bool = False,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[List[Optional[Tuple[Any, ...]]]]:
    """Single-call parallel batch `stat()`/`lstat()` (+ optional `access(R_OK)`) verifier via C11.

    Returns `None` when native is unavailable/disabled, or a list aligned 1-to-1
    with `paths` where each element is `None` (missing/error, or strictly `ENOENT` when `check_readable=True`) or:
      - `realpath=False, check_readable=False`: `(dev, ino, mtime_ns, size, kind)`
      - `realpath=True,  check_readable=False`: `(real_path, dev, ino, mtime_ns, size, kind)`
      - `realpath=False, check_readable=True`:  `(dev, ino, mtime_ns, size, kind, mode, readable)`
        (non-`ENOENT` `OSError` -> `(0, 0, -1, -1, -1, -1, 0)`)
      - `realpath=True,  check_readable=True`:  `(real_path, dev, ino, mtime_ns, size, kind, mode, readable)`
        (non-`ENOENT` `OSError` -> `("", 0, 0, -1, -1, -1, -1, 0)`)
      where `kind`: `1=file, 2=dir, 3=symlink, 0=other`, `mode`: `int(st.st_mode)`, `readable`: `1 | 0`.
    """
    if not paths:
        return []
    lib = load_native(home_dir, mock_only=mock_only)
    if lib is None:
        return None

    req = {
        "paths": [str(p) for p in paths],
        "follow_symlinks": bool(follow_symlinks),
        "realpath": bool(realpath),
        "check_readable": bool(check_readable),
    }
    raw_out = _call_json_kernel(lib, lib.br_stat_verify_batch, req)
    if not isinstance(raw_out, list) or len(raw_out) != len(paths):
        return None

    out: List[Optional[Tuple[Any, ...]]] = []
    if check_readable:
        if realpath:
            for ent in raw_out:
                if ent is None:
                    out.append(None)
                else:
                    out.append((str(ent[0]), int(ent[1]), int(ent[2]), int(ent[3]), int(ent[4]), int(ent[5]), int(ent[6]), int(ent[7])))
        else:
            for ent in raw_out:
                if ent is None:
                    out.append(None)
                else:
                    out.append((int(ent[0]), int(ent[1]), int(ent[2]), int(ent[3]), int(ent[4]), int(ent[5]), int(ent[6])))
    elif realpath:
        for ent in raw_out:
            if ent is None:
                out.append(None)
            else:
                out.append((str(ent[0]), int(ent[1]), int(ent[2]), int(ent[3]), int(ent[4]), int(ent[5])))
    else:
        for ent in raw_out:
            if ent is None:
                out.append(None)
            else:
                out.append((int(ent[0]), int(ent[1]), int(ent[2]), int(ent[3]), int(ent[4])))
    return out


class StatVerifyPlan:
    """Pre-compiled zero-JSON binary stat verification plan for `verify_stat_plan()`."""

    __slots__ = (
        "_lib",
        "_home_dir",
        "_path_bytes",
        "_paths_arr",
        "_ino_arr",
        "_mtime_arr",
        "_size_arr",
        "_mode_arr",
        "_rd_arr",
        "_count",
        "_flags",
    )

    def __init__(
        self,
        lib: ctypes.CDLL,
        home_dir: Optional[pathlib.Path],
        path_bytes: Tuple[bytes, ...],
        paths_arr: Any,
        ino_arr: Any,
        mtime_arr: Any,
        size_arr: Any,
        mode_arr: Any,
        rd_arr: Any,
        count: int,
        flags: int,
    ) -> None:
        self._lib = lib
        self._home_dir = home_dir
        self._path_bytes = path_bytes
        self._paths_arr = paths_arr
        self._ino_arr = ino_arr
        self._mtime_arr = mtime_arr
        self._size_arr = size_arr
        self._mode_arr = mode_arr
        self._rd_arr = rd_arr
        self._count = count
        self._flags = flags


def compile_stat_verify_plan(
    paths: Sequence[Union[str, bytes, pathlib.Path]],
    *,
    exp_ino: Optional[Sequence[int]] = None,
    exp_mtime_ns: Sequence[int],
    exp_size: Sequence[int],
    exp_mode: Optional[Sequence[int]] = None,
    exp_rd: Optional[Sequence[int]] = None,
    use_lstat_for_reg: bool = False,
    use_lstat_all: bool = False,
    allow_err_match: bool = False,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[StatVerifyPlan]:
    """Pre-compile UTF-8 path buffers + ctypes arrays for zero-JSON `verify_stat_plan()`.

    Returns `None` when native is disabled/unavailable or inputs are inconsistent.
    """
    lib = load_native(home_dir, mock_only=mock_only)
    if lib is None:
        return None
    n = len(paths)
    if len(exp_mtime_ns) != n or len(exp_size) != n:
        return None
    if exp_ino is not None and len(exp_ino) != n:
        return None
    if exp_mode is not None and len(exp_mode) != n:
        return None
    if exp_rd is not None and len(exp_rd) != n:
        return None
    if use_lstat_for_reg and exp_mode is None and n > 0:
        return None

    flags = 0
    if exp_ino is not None:
        flags |= 1
    if exp_mode is not None:
        flags |= 2
    if exp_rd is not None:
        flags |= 4
    if use_lstat_for_reg:
        flags |= 8
    if use_lstat_all:
        flags |= 16
    if allow_err_match:
        flags |= 32

    if n == 0:
        return StatVerifyPlan(lib, home_dir, (), None, None, None, None, None, None, 0, flags)

    path_bytes = tuple(
        p if isinstance(p, bytes) else os.fsencode(p)
        for p in paths
    )
    paths_arr = (ctypes.c_char_p * n)(*path_bytes)
    ino_arr = (ctypes.c_int64 * n)(*(int(x) for x in exp_ino)) if exp_ino is not None else None
    mtime_arr = (ctypes.c_int64 * n)(*(int(x) for x in exp_mtime_ns))
    size_arr = (ctypes.c_int64 * n)(*(int(x) for x in exp_size))
    mode_arr = (ctypes.c_int32 * n)(*(int(x) for x in exp_mode)) if exp_mode is not None else None
    rd_arr = (ctypes.c_int8 * n)(*(1 if x else 0 for x in exp_rd)) if exp_rd is not None else None
    return StatVerifyPlan(
        lib, home_dir, path_bytes, paths_arr, ino_arr, mtime_arr, size_arr, mode_arr, rd_arr, n, flags
    )


def verify_stat_plan(
    plan: Optional[StatVerifyPlan],
    *,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[bool]:
    """Run a compiled `StatVerifyPlan` in one zero-JSON, zero-alloc C call.

    Returns `True` if all signatures match, `False` on any mismatch, or `None` if
    `plan is None` or native is disabled/unavailable (`AGENT_LENS_NO_NATIVE=1`).
    """
    if plan is None or _native_disabled(mock_only=mock_only):
        return None
    if home_dir is not None and home_dir != plan._home_dir:
        lib = load_native(home_dir, mock_only=mock_only)
        if lib is None:
            return None
    else:
        lib = plan._lib
    if plan._count == 0:
        return True
    rc = lib.backread_verify_stat_sigs_bin(
        plan._paths_arr,
        plan._ino_arr,
        plan._mtime_arr,
        plan._size_arr,
        plan._mode_arr,
        plan._rd_arr,
        plan._count,
        plan._flags,
    )
    return bool(rc == 1)


def scan_external_heads_batch(
    entries: Sequence[Mapping[str, Any]],
    *,
    max_threads: int = 8,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """8-core lock-free Claude & Pi JSONL head/summary extractor for `external_sessions.py`.

    Each item in `entries`: `{"id": str (optional), "app"|"agent": "claude" | "pi", "path": str | Path}`.
    Returns `None` when native is unavailable/disabled, or a 1-to-1 list of dicts:
      - `{"id": str, "fallback": True, "error": False, "ioError": False}` for unsupported apps or non-string metadata
      - `{"id": str, "fallback": False, "error": True, "ioError": True}` on open/fstat error
      - `{"id": str, "fallback": False, "error": False, "ioError": False,
          "malformedLines": int, "cwd": str, "title": str, "sid": str, "model": str,
          "maxTs": float, "stat": (dev, ino, mtime_ns, size, mode),
          "userTexts": List[List[str]]}`
        (each item in `userTexts` is the list of non-empty trimmed text parts for one non-tool_result user turn;
         Python runs `next((t for t in parts if not _is_noise_user_text(t)), "")` for 100% parity!)
    """
    if not entries:
        return []
    lib = load_native(home_dir, mock_only=mock_only)
    if lib is None:
        return None

    req = [
        {
            "id": str(e.get("id") or ""),
            "agent": str(e.get("app") or e.get("agent") or ""),
            "path": str(e.get("path") or ""),
        }
        for e in entries
    ]
    raw_out = _call_json_kernel(lib, lib.br_scan_external_heads_batch, req, max_threads=max_threads)
    if not isinstance(raw_out, list) or len(raw_out) != len(req):
        return None

    out: List[Dict[str, Any]] = []
    for rec in raw_out:
        if not isinstance(rec, dict):
            return None
        rid = str(rec.get("id") or "")
        if rec.get("fallback"):
            out.append({"id": rid, "fallback": True, "error": False, "ioError": False})
        elif rec.get("ioError") or rec.get("error"):
            out.append({"id": rid, "fallback": False, "error": True, "ioError": True})
        else:
            st = rec.get("stat") or [0, 0, 0, 0, 0]
            out.append({
                "id": rid,
                "fallback": False,
                "error": False,
                "ioError": False,
                "malformedLines": int(rec.get("malformedLines") or 0),
                "cwd": str(rec.get("cwd") or ""),
                "title": str(rec.get("title") or ""),
                "sid": str(rec.get("sid") or ""),
                "model": str(rec.get("model") or ""),
                "maxTs": float(rec.get("maxTs") or 0.0),
                "stat": (int(st[0]), int(st[1]), int(st[2]), int(st[3]), int(st[4])),
                "userTexts": [[str(t) for t in grp] for grp in (rec.get("userTexts") or ())],
            })
    return out


def filter_activity_tails_batch(
    entries: Sequence[Mapping[str, Any]],
    *,
    window: int = 524288,
    max_threads: int = 8,
    home_dir: Optional[pathlib.Path] = None,
    mock_only: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """8-core lock-free tail `pread` + strict JSON validator & compact `Trace.feed` event extractor.

    Each item in `entries`: `{"id": str (optional), "path": str | Path, "size": int (optional)}`.
    Returns `None` when native is unavailable/disabled, or a 1-to-1 list of dicts:
      `{"id": str, "fallback": bool, "error": bool, "partial": bool, "hadParseError": bool,
        "events": List[Tuple[int, Dict[str, Any]]]}`
      where each event is `(byte_offset, compact_dict)` ready to pass directly to `Trace.feed(ev)`
      (zero second `json.loads()`).
    """
    if not entries:
        return []
    lib = load_native(home_dir, mock_only=mock_only)
    if lib is None:
        return None

    req_entries = []
    for e in entries:
        item: Dict[str, Any] = {
            "id": str(e.get("id") or ""),
            "path": str(e.get("path") or ""),
        }
        if "size" in e and e["size"] is not None:
            item["size"] = int(e["size"])
        req_entries.append(item)

    req = {"window": int(window), "entries": req_entries}
    raw_out = _call_json_kernel(lib, lib.br_filter_activity_tails_batch, req, max_threads=max_threads)
    if not isinstance(raw_out, list) or len(raw_out) != len(req_entries):
        return None

    out: List[Dict[str, Any]] = []
    for rec in raw_out:
        if not isinstance(rec, dict):
            return None
        out.append({
            "id": str(rec.get("id") or ""),
            "fallback": bool(rec.get("fallback", False)),
            "error": bool(rec.get("error", False)),
            "partial": bool(rec.get("partial", False)),
            "hadParseError": bool(rec.get("hadParseError", False)),
            "events": [(int(ev[0]), ev[1]) for ev in (rec.get("events") or ())],
        })
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Backread native C11 accelerator builder")
    parser.add_argument("--build", action="store_true", help="Compile native dylib into <home>/.agent-lens/native/")
    parser.add_argument("--force", action="store_true", help="Force recompile even if current hash exists")
    parser.add_argument("--home", default="", help="Override home directory (defaults to Path.home())")
    args = parser.parse_args(argv)

    home = pathlib.Path(args.home).expanduser() if args.home else None
    if args.build:
        info = build_native(home, force=args.force, low_priority=False)
        if info is None:
            print(json.dumps({"built": False, "reason": "disabled_or_unavailable", "sha": _SOURCE_SHA12}))
            return 0
        print(json.dumps({"built": True, **info}))
        return 0

    loaded = load_native(home) is not None
    probe = _find_c_compiler()
    print(json.dumps({"loaded": loaded, "sha": _SOURCE_SHA12, "compiler": probe[0] if probe else None}))
    return 0


__all__ = [
    "load_native",
    "is_native_available",
    "build_native",
    "ensure_native_build_async",
    "scan_usage_files",
    "scan_transcripts_lite",
    "extract_messages_batch",
    "scandir_stat_batch",
    "stat_verify_batch",
    "StatVerifyPlan",
    "compile_stat_verify_plan",
    "verify_stat_plan",
    "scan_external_heads_batch",
    "filter_activity_tails_batch",
    "main",
]
