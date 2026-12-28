"""Opt-in reversible observer integration manager for Pi, Claude Code, and Codex.

All integrations default OFF. Installing or uninstalling requires explicit user
confirmation, mandatory revision matching, per-target file locking, parent
symlink validation, exclusive timestamped backups, ownership digest tracking,
and preserves unrelated user configuration edits.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import pathlib
import re
import secrets
import shlex
import shutil
import stat
import sys
import tempfile
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from .runtime_paths import resolve_agent_lens_home
from .live_inbox import read_live_inbox_status
from .schema import display_path

BACKREAD_HOOK_MARKER = "backread-live-observer"
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LIVE_EMIT_SCRIPT = (pathlib.Path(__file__).resolve().parent / "live_emit.py").resolve()
VALID_OBSERVER_AGENTS = ("pi", "claude", "codex")
_LOG = logging.getLogger(__name__)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _revision_from_bytes(data: Optional[bytes]) -> str:
    if data is None:
        return "absent"
    return _sha256_bytes(data)[:16]


def _read_exact_file(path: pathlib.Path) -> Tuple[Optional[bytes], str]:
    """Read target file without following symlinks or blocking on FIFOs. Returns (bytes_or_none, status)."""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        return None, "unreadable"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "not_regular"
        chunks: List[bytes] = []
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            chunks.append(buf)
        return b"".join(chunks), "ok"
    except OSError:
        return None, "unreadable"
    finally:
        os.close(fd)


def _file_revision(path: pathlib.Path) -> str:
    data, status = _read_exact_file(path)
    if status == "absent":
        return "absent"
    if status != "ok" or data is None:
        return "unreadable"
    return _revision_from_bytes(data)


def _has_symlink_component(target: pathlib.Path, stop_at: pathlib.Path) -> bool:
    """Return True if any path component strictly below stop_at up through target is a symlink."""
    try:
        rel = target.relative_to(stop_at)
    except ValueError:
        rel = None
    cur = stop_at
    if cur.is_symlink():
        return True
    if rel is None:
        return target.is_symlink() or any(p.is_symlink() for p in target.parents if p != p.parent)
    for part in rel.parts:
        cur = cur / part
        try:
            st = os.lstat(str(cur))
            if stat.S_ISLNK(st.st_mode):
                return True
        except FileNotFoundError:
            break
        except OSError:
            return True
    return False


class _RevisionConflictError(Exception):
    def __init__(self, current_revision: str) -> None:
        super().__init__(current_revision)
        self.current_revision = current_revision


def _atomic_write_text(
    path: pathlib.Path,
    text: str,
    *,
    mode: int = 0o600,
    pre_replace_check: Optional[Callable[[], None]] = None,
) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"), mode=mode, pre_replace_check=pre_replace_check)


def _atomic_write_bytes(
    path: pathlib.Path,
    content: bytes,
    *,
    mode: int = 0o600,
    pre_replace_check: Optional[Callable[[], None]] = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".backread-obs-", dir=str(path.parent))
    try:
        try:
            os.fchmod(fd, mode)
        except OSError as exc:
            _LOG.debug("Temp observer chmod skipped: %s", exc)
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if pre_replace_check is not None:
            pre_replace_check()
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            _LOG.debug("Temp observer file cleanup skipped: %s", exc)
        raise


def _backup_bytes(raw_bytes: Optional[bytes], target: pathlib.Path, backup_root: pathlib.Path, label: str) -> str:
    """Create a collision-free exclusive 0600 backup copy of exact replaced bytes."""
    if raw_bytes is None:
        return ""
    if backup_root.is_symlink():
        raise OSError("backup_root must not be a symlink")
    dest_dir = backup_root / "observer_backups"
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dest_dir.is_symlink():
        raise OSError("observer_backups must not be a symlink")
    stamp = dt.datetime.now(tz=dt.timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    nonce = secrets.token_hex(4)
    dest = dest_dir / f"{stamp}_{nonce}_{label}_{target.name}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(dest), flags, 0o600)
    try:
        view = memoryview(raw_bytes)
        written = 0
        while written < len(raw_bytes):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short backup write")
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)
    return str(dest)


@contextlib.contextmanager
def _observer_target_lock(backup_root: pathlib.Path, clean_agent: str) -> Iterator[None]:
    lock_dir = backup_root / "observer_locks"
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = lock_dir / f"{clean_agent}.lock"
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            _LOG.debug("Observer lock release skipped: %s", exc)
        os.close(fd)


def _ownership_state_path(backup_root: pathlib.Path) -> pathlib.Path:
    return backup_root / "observer_state.json"


@contextlib.contextmanager
def _observer_state_lock(backup_root: pathlib.Path) -> Iterator[None]:
    """Global lock serializing observer_state.json read-modify-write across agents (R6)."""
    lock_dir = backup_root / "observer_locks"
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = lock_dir / "_state.lock"
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            _LOG.debug("Observer state lock release skipped: %s", exc)
        os.close(fd)


def _load_ownership_state(backup_root: pathlib.Path) -> Dict[str, Any]:
    path = _ownership_state_path(backup_root)
    raw, status = _read_exact_file(path)
    if status != "ok" or raw is None:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (UnicodeDecodeError, ValueError):
        return {}


def _update_ownership_state(backup_root: pathlib.Path, clean_agent: str, record: Optional[Dict[str, Any]]) -> None:
    if backup_root.is_symlink():
        return
    backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _ownership_state_path(backup_root)
    if path.is_symlink():
        return
    with _observer_state_lock(backup_root):
        state = _load_ownership_state(backup_root)
        if record is None:
            state.pop(clean_agent, None)
        else:
            state[clean_agent] = record
        _atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n", mode=0o600)


def _resolved_python_exe() -> str:
    exe = sys.executable or shutil.which("python3") or "python3"
    try:
        return str(pathlib.Path(exe).resolve())
    except OSError:
        return str(exe)


def _resolved_home_path(agent_lens_home: Optional[pathlib.Path]) -> pathlib.Path:
    return resolve_agent_lens_home(agent_lens_home).resolve()


def _emitter_command(source: str, event_type: str, *, agent_lens_home: Optional[pathlib.Path] = None) -> str:
    """Build a CWD-isolated, shell-quoted command invoking live_emit.py directly via `python -I`."""
    py = _resolved_python_exe()
    eff_home = _resolved_home_path(agent_lens_home)
    parts = [
        shlex.quote(py),
        "-I",
        shlex.quote(str(LIVE_EMIT_SCRIPT)),
        "--source",
        shlex.quote(source),
        "--event",
        shlex.quote(event_type),
        "--home",
        shlex.quote(str(eff_home)),
    ]
    return f"{' '.join(parts)} # {BACKREAD_HOOK_MARKER}"


def _pi_extension_content(agent_lens_home: Optional[pathlib.Path] = None) -> str:
    py = _resolved_python_exe()
    eff_home = _resolved_home_path(agent_lens_home)
    script_str = str(LIVE_EMIT_SCRIPT)
    return (
        f"// {BACKREAD_HOOK_MARKER} v2 (opt-in read-only telemetry; safe to remove)\n"
        'import { spawn } from "node:child_process";\n'
        'import { randomUUID } from "node:crypto";\n'
        "\n"
        "function emit(eventType: string, payload: Record<string, unknown>) {\n"
        "  try {\n"
        f"    const child = spawn({json.dumps(py)}, ['-I', {json.dumps(script_str)}, '--source', 'pi_extension', '--event', eventType, '--home', {json.dumps(str(eff_home))}], {{\n"
        "      stdio: ['pipe', 'ignore', 'ignore'],\n"
        "      detached: true,\n"
        "    });\n"
        "    child.on('error', () => {});\n"
        "    child.stdin?.on('error', () => {});\n"
        "    child.stdin?.end(JSON.stringify(payload));\n"
        "    child.unref();\n"
        "  } catch {\n"
        "    // Never disrupt Pi session execution\n"
        "  }\n"
        "}\n"
        "\n"
        "function resolveSessionId(ctx: any): string {\n"
        "  try {\n"
        "    const sm = ctx?.sessionManager;\n"
        "    if (sm && typeof sm.getSessionId === 'function') {\n"
        "      const id = sm.getSessionId();\n"
        "      if (typeof id === 'string' && id.trim()) return id.trim();\n"
        "    }\n"
        "  } catch {\n"
        "    // Ignore accessor failures\n"
        "  }\n"
        "  return typeof ctx?.sessionId === 'string' ? ctx.sessionId.trim() : '';\n"
        "}\n"
        "\n"
        "export default function backreadObserver(pi: any) {\n"
        "  const prompts = new Map<string, string[]>();\n"
        "  let sequence = 0;\n"
        "  pi.on('ui_prompt_start', (ev: any, ctx: any) => {\n"
        "    const session_id = resolveSessionId(ctx);\n"
        "    const request_id = randomUUID();\n"
        "    prompts.set(session_id, [...(prompts.get(session_id) || []), request_id]);\n"
        "    emit('ui_prompt_start', { session_id, request_id, sourceSequence: ++sequence, promptTimeMs: Date.now(), cwd: process.cwd(), summary: ev?.title || ev?.kind || 'Pi UI prompt open' });\n"
        "  });\n"
        "  pi.on('ui_prompt_end', (_ev: any, ctx: any) => {\n"
        "    const session_id = resolveSessionId(ctx);\n"
        "    const request_id = prompts.get(session_id)?.pop();\n"
        "    emit('ui_prompt_end', { session_id, request_id, sourceSequence: ++sequence, promptTimeMs: Date.now(), cwd: process.cwd(), summary: 'Pi UI prompt closed' });\n"
        "  });\n"
        "  pi.on('agent_end', (_ev: any, ctx: any) => {\n"
        "    const session_id = resolveSessionId(ctx);\n"
        "    prompts.delete(session_id);\n"
        "    emit('turn_stop', { session_id, sourceSequence: ++sequence, promptTimeMs: Date.now(), cwd: process.cwd(), summary: 'Pi turn ended' });\n"
        "  });\n"
        "}\n"
    )


_PYTHON_EXE_NAME_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$", re.IGNORECASE)
_SHELL_PUNCT_CHARS = frozenset("&|;<>()\n\r")
_VALID_EMITTER_EVENTS = frozenset({
    "tool_start",
    "tool_end",
    "tool_failure",
    "permission_request",
    "permission_notification",
    "turn_stop",
    "session_start",
    "session_end",
    "ui_prompt_start",
    "ui_prompt_end",
})


def _is_canonical_emitter_command(cmd: str) -> bool:
    """Return True ONLY when cmd matches the exact byte-for-byte shlex.quote canonical _emitter_command() format."""
    raw = str(cmd or "").strip()
    marker_suffix = f" # {BACKREAD_HOOK_MARKER}"
    if not raw or not raw.endswith(marker_suffix) or "\n" in raw or "\r" in raw or "\x00" in raw:
        return False
    body = raw[: -len(marker_suffix)]
    if not body or body != body.strip():
        return False
    try:
        tokens = shlex.split(body, posix=True)
    except ValueError:
        return False
    # Exact canonical structure & flag order emitted by _emitter_command():
    # <python> -I <live_emit.py> --source <src> --event <ev> --home <dir>
    if len(tokens) != 9:
        return False
    # Round-trip byte equality against shlex.quote mathematically eliminates ALL unquoted operators,
    # double-quoted variable expansions, backticks, comments, and backslash-escaped quote tricks.
    if body != " ".join(shlex.quote(t) for t in tokens):
        return False
    exe_path = tokens[0]
    if not os.path.isabs(exe_path) or exe_path != os.path.normpath(exe_path):
        return False
    try:
        if exe_path != os.path.realpath(exe_path):
            return False
    except OSError:
        return False
    exe_base = os.path.basename(exe_path)
    if not _PYTHON_EXE_NAME_RE.fullmatch(exe_base):
        return False
    if tokens[1] != "-I":
        return False
    if tokens[2] != str(LIVE_EMIT_SCRIPT):
        return False
    if tokens[3] != "--source" or tokens[5] != "--event" or tokens[7] != "--home":
        return False
    if tokens[4] not in ("claude_hook", "codex_hook", "pi_extension", "osc_7501"):
        return False
    if tokens[6] not in _VALID_EMITTER_EVENTS:
        return False
    home_val = tokens[8]
    if (
        not home_val
        or not os.path.isabs(home_val)
        or home_val != os.path.normpath(home_val)
        or "\n" in home_val
        or "\r" in home_val
        or "\x00" in home_val
    ):
        return False
    try:
        if home_val != os.path.realpath(home_val):
            return False
    except OSError:
        return False
    return True


def _collect_desired_commands(desired: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    cmds: List[str] = []
    for entries in desired.values():
        for entry in entries:
            for h in (entry.get("hooks") or ()):
                if isinstance(h, dict) and isinstance(h.get("command"), str) and h["command"].strip():
                    cmds.append(h["command"].strip())
    return sorted(set(cmds))


def _expected_hooks_by_event(desired: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[Dict[str, Any]]]:
    """Return exact canonical installer leaf hook dicts per hook event slot."""
    by_ev: Dict[str, List[Dict[str, Any]]] = {}
    for ev_name, entries in desired.items():
        leaves: List[Dict[str, Any]] = []
        for entry in entries:
            for h in (entry.get("hooks") or ()):
                if isinstance(h, dict) and "hooks" not in h and h.get("type") == "command" and isinstance(h.get("command"), str):
                    leaves.append(copy.deepcopy(h))
        if leaves:
            by_ev[ev_name] = leaves
    return by_ev


def _json_strict_equal(a: Any, b: Any) -> bool:
    """Strict JSON value equality rejecting Python's `True == 1` / `False == 0` coercion."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return len(a) == len(b) and a.keys() == b.keys() and all(_json_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_strict_equal(x, y) for x, y in zip(a, b))
    return bool(a == b)


_CANONICAL_EVENT_SLOTS: Dict[str, Dict[str, str]] = {
    "claude": {
        "session_start": "SessionStart",
        "permission_request": "PermissionRequest",
        "permission_notification": "Notification",
        "tool_failure": "PostToolUseFailure",
        "turn_stop": "Stop",
        "session_end": "SessionEnd",
    },
    "codex": {
        "permission_request": "PermissionRequest",
        "tool_end": "PostToolUse",
        "turn_stop": "Stop",
    },
}


def _recorded_hooks_by_event(agent_state: Any, clean_agent: str) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """Return exact recorded Backread leaf hooks per event slot, or None when unrecorded."""
    if not isinstance(agent_state, dict):
        return None
    raw_by_ev = agent_state.get("installedEntriesByEvent")
    if isinstance(raw_by_ev, dict) and raw_by_ev:
        out: Dict[str, List[Dict[str, Any]]] = {}
        for ev_name, entries in raw_by_ev.items():
            if not isinstance(ev_name, str) or not isinstance(entries, list):
                continue
            valid = [
                copy.deepcopy(e)
                for e in entries
                if isinstance(e, dict)
                and "hooks" not in e
                and e.get("type") == "command"
                and isinstance(e.get("command"), str)
                and e["command"]
            ]
            if valid:
                out[ev_name] = valid
        return out
    raw_cmds = agent_state.get("installedCommands")
    if isinstance(raw_cmds, list) and raw_cmds:
        # Legacy state.json fallback (before installedEntriesByEvent): reconstruct exact provider leaf + event slot
        slot_map = _CANONICAL_EVENT_SLOTS.get(clean_agent, {})
        legacy_out: Dict[str, List[Dict[str, Any]]] = {}
        for cmd in raw_cmds:
            if not isinstance(cmd, str) or not cmd:
                continue
            try:
                toks = shlex.split(cmd)
            except ValueError:
                continue
            ev_type = ""
            for i_tok, tok in enumerate(toks):
                if tok == "--event" and i_tok + 1 < len(toks):
                    ev_type = toks[i_tok + 1]
                    break
            slot = slot_map.get(ev_type)
            if not slot:
                continue
            leaf: Dict[str, Any] = {"type": "command", "command": cmd}
            if clean_agent == "claude":
                leaf["async"] = True
            legacy_out.setdefault(slot, []).append(leaf)
        return legacy_out
    return None


def _is_direct_backread_hook(
    entry: Any,
    *,
    allowed_entries: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Match ONLY exact Backread-owned leaf command hooks (strict JSON equality per event slot)."""
    if not isinstance(entry, dict) or "hooks" in entry:
        return False
    if entry.get("type") != "command":
        return False
    cmd = entry.get("command")
    if not isinstance(cmd, str) or not cmd:
        return False
    if allowed_entries:
        return any(_json_strict_equal(entry, exp) for exp in allowed_entries)
    return False


_CANONICAL_EVENT_MATCHERS: Dict[str, Dict[str, Optional[str]]] = {
    "claude": {
        "SessionStart": None,
        "PermissionRequest": None,
        "Notification": "permission_prompt",
        "PostToolUseFailure": None,
        "Stop": None,
        "SessionEnd": None,
    },
    "codex": {
        "PermissionRequest": None,
        "PostToolUse": None,
        "Stop": None,
    },
}


def _expected_matchers_by_event(desired: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[Optional[str]]]:
    """Return canonical wrapper matcher values (None means no `matcher` key) per event slot."""
    by_ev: Dict[str, List[Optional[str]]] = {}
    for ev_name, entries in desired.items():
        matchers: List[Optional[str]] = []
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                m = entry.get("matcher") if "matcher" in entry else None
                if m not in matchers:
                    matchers.append(m)
        if matchers:
            by_ev[ev_name] = matchers
    return by_ev


def _recorded_matchers_by_event(agent_state: Any, clean_agent: str) -> Optional[Dict[str, List[Optional[str]]]]:
    """Return recorded canonical wrapper matchers per event slot (supporting fresh and legacy state.json)."""
    if not isinstance(agent_state, dict):
        return None
    raw_m = agent_state.get("installedMatchersByEvent")
    if isinstance(raw_m, dict) and raw_m:
        out: Dict[str, List[Optional[str]]] = {}
        for ev_name, vals in raw_m.items():
            if isinstance(ev_name, str) and isinstance(vals, list):
                out[ev_name] = [v if (v is None or isinstance(v, str)) else None for v in vals]
        return out
    if agent_state.get("installedEntriesByEvent") or agent_state.get("installedCommands"):
        # Legacy state.json compatibility: reconstruct canonical provider matchers
        slot_matchers = _CANONICAL_EVENT_MATCHERS.get(clean_agent, {})
        return {ev: [m] for ev, m in slot_matchers.items()}
    return None


def _wrapper_matches_canonical_scope(wrapper: Dict[str, Any], expected_matchers: Optional[List[Optional[str]]]) -> bool:
    """Return True iff wrapper carries only canonical keys and an unmodified expected matcher."""
    if not set(wrapper.keys()).issubset({"hooks", "matcher"}):
        return False
    if expected_matchers is None:
        return True
    if "matcher" not in wrapper:
        return any(m is None for m in expected_matchers)
    w_m = wrapper["matcher"]
    return any(m is not None and _json_strict_equal(w_m, m) for m in expected_matchers)


def _strip_backread_from_list(
    items: List[Any],
    *,
    allowed_entries: Optional[List[Dict[str, Any]]] = None,
    expected_matchers: Optional[List[Optional[str]]] = None,
) -> Tuple[List[Any], int]:
    """Recursively strip Backread-owned leaf hooks, preserving mixed wrappers and user-modified wrapper scopes."""
    kept: List[Any] = []
    removed = 0
    for item in items:
        if _is_direct_backread_hook(item, allowed_entries=allowed_entries):
            removed += 1
            continue
        if isinstance(item, dict) and isinstance(item.get("hooks"), list):
            kept_sub, sub_removed = _strip_backread_from_list(
                item["hooks"],
                allowed_entries=allowed_entries,
            )
            if kept_sub:
                # Mixed wrapper containing user hooks alongside Backread hooks: strip ONLY Backread leaves, keep user wrapper intact
                removed += sub_removed
                clone = copy.deepcopy(item)
                clone["hooks"] = kept_sub
                kept.append(clone)
            elif sub_removed > 0 and _wrapper_matches_canonical_scope(item, expected_matchers):
                # Pure canonical Backread wrapper with unmodified matcher scope: remove leaf and drop empty wrapper
                removed += sub_removed
                continue
            else:
                # Wrapper carries user-modified matcher or extra user fields (or no Backread leaves): preserve wrapper AND leaf intact
                kept.append(copy.deepcopy(item))
            continue
        kept.append(copy.deepcopy(item))
    return kept, removed


def _count_backread_in_list(
    items: List[Any],
    *,
    allowed_entries: Optional[List[Dict[str, Any]]] = None,
) -> int:
    total = 0
    for item in items:
        if _is_direct_backread_hook(item, allowed_entries=allowed_entries):
            total += 1
        elif isinstance(item, dict) and isinstance(item.get("hooks"), list):
            total += _count_backread_in_list(
                item["hooks"],
                allowed_entries=allowed_entries,
            )
    return total


def _claude_hook_entries(agent_lens_home: Optional[pathlib.Path]) -> Dict[str, List[Dict[str, Any]]]:
    def _wrap(event_type: str, matcher: str = "") -> Dict[str, Any]:
        item: Dict[str, Any] = {
            "hooks": [
                {
                    "type": "command",
                    "command": _emitter_command("claude_hook", event_type, agent_lens_home=agent_lens_home),
                    "async": True,
                }
            ]
        }
        if matcher:
            item["matcher"] = matcher
        return item

    return {
        "SessionStart": [_wrap("session_start")],
        "PermissionRequest": [_wrap("permission_request")],
        "Notification": [_wrap("permission_notification", matcher="permission_prompt")],
        "PostToolUseFailure": [_wrap("tool_failure")],
        "Stop": [_wrap("turn_stop")],
        "SessionEnd": [_wrap("session_end")],
    }


def _codex_hook_entries(agent_lens_home: Optional[pathlib.Path]) -> Dict[str, List[Dict[str, Any]]]:
    def _wrap(event_type: str) -> Dict[str, Any]:
        return {
            "hooks": [
                {
                    "type": "command",
                    "command": _emitter_command("codex_hook", event_type, agent_lens_home=agent_lens_home),
                }
            ]
        }

    return {
        "PermissionRequest": [_wrap("permission_request")],
        "PostToolUse": [_wrap("tool_end")],
        "Stop": [_wrap("turn_stop")],
    }


def _merge_hooks_json(
    existing: Dict[str, Any],
    desired: Dict[str, List[Dict[str, Any]]],
    *,
    recorded_by_event: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    recorded_matchers: Optional[Dict[str, List[Optional[str]]]] = None,
) -> Dict[str, Any]:
    out = copy.deepcopy(existing)
    hooks = out.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        out["hooks"] = hooks
    expected_by_ev = _expected_hooks_by_event(desired)
    expected_matchers_by_ev = _expected_matchers_by_event(desired)
    for ev_name, entries in desired.items():
        cur_list = hooks.get(ev_name)
        allowed = list(expected_by_ev.get(ev_name, []))
        if recorded_by_event and ev_name in recorded_by_event:
            allowed.extend(recorded_by_event[ev_name])
        exp_m = list(expected_matchers_by_ev.get(ev_name, []))
        if recorded_matchers and ev_name in recorded_matchers:
            for m_val in recorded_matchers[ev_name]:
                if m_val not in exp_m:
                    exp_m.append(m_val)
        cleaned, _ = (
            _strip_backread_from_list(cur_list, allowed_entries=allowed, expected_matchers=exp_m)
            if isinstance(cur_list, list)
            else ([], 0)
        )
        cleaned.extend(copy.deepcopy(entries))
        hooks[ev_name] = cleaned
    return out


def _strip_hooks_json(
    existing: Dict[str, Any],
    *,
    expected_by_event: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    expected_matchers_by_event: Optional[Dict[str, List[Optional[str]]]] = None,
) -> Tuple[Dict[str, Any], int]:
    out = copy.deepcopy(existing)
    hooks = out.get("hooks")
    if not isinstance(hooks, dict):
        return out, 0
    removed = 0
    for ev_name in list(hooks.keys()):
        cur_list = hooks.get(ev_name)
        if not isinstance(cur_list, list):
            continue
        allowed = expected_by_event.get(ev_name, []) if expected_by_event is not None else None
        exp_m = expected_matchers_by_event.get(ev_name, []) if expected_matchers_by_event is not None else None
        kept, ev_removed = _strip_backread_from_list(
            cur_list,
            allowed_entries=allowed,
            expected_matchers=exp_m,
        )
        removed += ev_removed
        if kept:
            hooks[ev_name] = kept
        elif ev_removed > 0:
            hooks.pop(ev_name, None)
    return out, removed


def _count_installed_hooks(
    data: Any,
    *,
    expected_by_event: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> int:
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return 0
    total = 0
    for ev_name, val in data["hooks"].items():
        if isinstance(val, list):
            allowed = expected_by_event.get(ev_name, []) if expected_by_event is not None else None
            total += _count_backread_in_list(val, allowed_entries=allowed)
    return total


def _redacted_json_preview(existing_obj: Dict[str, Any], desired: Dict[str, List[Dict[str, Any]]]) -> str:
    """Return a hooks-only preview delta so unrelated settings/env secrets are never echoed."""
    preserved_keys = sorted(k for k in existing_obj.keys() if k != "hooks")
    preview_obj: Dict[str, Any] = {}
    if preserved_keys:
        preview_obj["_preservedTopLevelKeys"] = preserved_keys
    preview_obj["addedOrUpdatedHooks"] = desired
    return json.dumps(preview_obj, ensure_ascii=False, indent=2) + "\n"


def _target_for_agent(agent: str, home_dir: pathlib.Path) -> pathlib.Path:
    if agent == "pi":
        return home_dir / ".pi" / "agent" / "extensions" / "backread-observer.ts"
    if agent == "claude":
        return home_dir / ".claude" / "settings.json"
    if agent == "codex":
        return home_dir / ".codex" / "hooks.json"
    raise ValueError(f"Unsupported observer agent: {agent}")


def observer_coverage(
    home: pathlib.Path, agent: str, agent_lens_home: Optional[pathlib.Path],
) -> dict:
    """Compare the current slots with this installation, without implying runtime trust."""
    target = _target_for_agent(agent, home)
    if _has_symlink_component(target, home):
        return {"state": "unreadable"}
    raw, status = _read_exact_file(target)
    if status == "absent":
        return {"state": "absent"}
    if status != "ok" or raw is None:
        return {"state": "unreadable"}
    if agent == "pi":
        expected = _pi_extension_content(agent_lens_home).encode()
        return {"state": "complete" if raw == expected else "different"}

    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return {"state": "unreadable"}
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        return {"state": "unreadable"}
    desired = (_codex_hook_entries if agent == "codex" else _claude_hook_entries)(agent_lens_home)
    matchers = _expected_matchers_by_event(desired)
    missing = []
    for slot, leaves in _expected_hooks_by_event(desired).items():
        entries = data.get("hooks", {}).get(slot, [])
        if not isinstance(entries, list):
            return {"state": "unreadable"}
        if not any(
            isinstance(group, dict) and _wrapper_matches_canonical_scope(group, matchers[slot])
            and isinstance(group.get("hooks"), list)
            and any(_is_direct_backread_hook(h, allowed_entries=leaves) for h in group["hooks"])
            for group in entries
        ):
            missing.append(slot)
    if not missing:
        return {"state": "complete"}
    if len(missing) == len(desired):
        return {"state": "different" if BACKREAD_HOOK_MARKER.encode() in raw else "absent"}
    return {"state": "partial", "missing": missing}


def get_observer_status(
    home_dir: pathlib.Path,
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Read-only inspection of installed opt-in observer hooks and live inbox health."""
    home = home_dir.expanduser()
    agents_out: List[Dict[str, Any]] = []

    # Pi
    pi_target = _target_for_agent("pi", home)
    pi_detected = (home / ".pi").is_dir() or bool(shutil.which("pi"))
    pi_bytes, pi_st = _read_exact_file(pi_target)
    pi_installed = bool(
        pi_st == "ok" and pi_bytes is not None and BACKREAD_HOOK_MARKER in pi_bytes.decode("utf-8", errors="replace")
    )
    agents_out.append({
        "agent": "pi",
        "label": "Pi",
        "detected": pi_detected,
        "installed": pi_installed,
        "targetPath": str(pi_target),
        "displayPath": display_path(pi_target, home),
        "revision": _revision_from_bytes(pi_bytes) if pi_st in ("ok", "absent") else "unreadable",
        "events": ["ui_prompt_start", "ui_prompt_end", "turn_stop"],
        "notes": "Recommended pilot: native ui_prompt_start / ui_prompt_end waiting intervals without blocking Pi.",
    })

    # Claude Code
    claude_target = _target_for_agent("claude", home)
    claude_detected = (home / ".claude").is_dir() or bool(shutil.which("claude"))
    claude_bytes, claude_st = _read_exact_file(claude_target)
    claude_data: Dict[str, Any] = {}
    if claude_st == "ok" and claude_bytes is not None:
        try:
            parsed = json.loads(claude_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                claude_data = parsed
        except (UnicodeDecodeError, ValueError):
            claude_data = {}
    claude_expected = _expected_hooks_by_event(_claude_hook_entries(agent_lens_home))
    agents_out.append({
        "agent": "claude",
        "label": "Claude Code",
        "detected": claude_detected,
        "installed": _count_installed_hooks(claude_data, expected_by_event=claude_expected) > 0,
        "targetPath": str(claude_target),
        "displayPath": display_path(claude_target, home),
        "revision": _revision_from_bytes(claude_bytes) if claude_st in ("ok", "absent") else "unreadable",
        "events": ["SessionStart", "PermissionRequest", "Notification(permission_prompt)", "PostToolUseFailure", "Stop", "SessionEnd"],
        "notes": "Async command hooks; omits high-volume PreToolUse by default and emits no tool decisions.",
    })

    # Codex
    codex_target = _target_for_agent("codex", home)
    codex_detected = (home / ".codex").is_dir() or bool(shutil.which("codex"))
    codex_bytes, codex_st = _read_exact_file(codex_target)
    codex_data: Dict[str, Any] = {}
    if codex_st == "ok" and codex_bytes is not None:
        try:
            parsed = json.loads(codex_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                codex_data = parsed
        except (UnicodeDecodeError, ValueError):
            codex_data = {}
    codex_expected = _expected_hooks_by_event(_codex_hook_entries(agent_lens_home))
    agents_out.append({
        "agent": "codex",
        "label": "Codex",
        "detected": codex_detected,
        "installed": _count_installed_hooks(codex_data, expected_by_event=codex_expected) > 0,
        "targetPath": str(codex_target),
        "displayPath": display_path(codex_target, home),
        "revision": _revision_from_bytes(codex_bytes) if codex_st in ("ok", "absent") else "unreadable",
        "events": ["PermissionRequest", "PostToolUse", "Stop"],
        "notes": "Codex requires its own hook trust approval before non-managed hooks become active.",
    })

    return {
        "ok": True,
        "agents": agents_out,
        "liveInbox": read_live_inbox_status(agent_lens_home=agent_lens_home),
    }


def plan_or_apply_observer_install(
    agent: str,
    *,
    home_dir: pathlib.Path,
    backup_root: pathlib.Path,
    agent_lens_home: Optional[pathlib.Path] = None,
    dry_run: bool = True,
    confirmed: bool = False,
    expected_revision: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Preview (dry_run=True) or apply (dry_run=False, confirmed=True) opt-in observer hooks."""
    clean_agent = str(agent or "").strip().lower()
    if clean_agent not in VALID_OBSERVER_AGENTS:
        return 400, {"ok": False, "error": "unsupported_agent", "message": f"Unsupported agent: {agent!r}"}

    if not dry_run:
        if not confirmed:
            return 400, {"ok": False, "error": "confirmation_required", "message": "Explicit user confirmation is required before writing agent configuration."}
        if expected_revision is None or not str(expected_revision).strip():
            return 400, {"ok": False, "error": "missing_revision", "message": "expectedRevision is required before applying configuration changes."}

    home = home_dir.expanduser()
    target = _target_for_agent(clean_agent, home)
    if _has_symlink_component(target, home) or backup_root.is_symlink():
        return 400, {"ok": False, "error": "symlink_target_forbidden", "message": "Refusing to write through a symlinked target or parent directory."}

    def _compute(raw_bytes: Optional[bytes], status: str) -> Tuple[int, Dict[str, Any]]:
        if status not in ("ok", "absent"):
            return 400, {"ok": False, "error": "unreadable_target", "message": "Target path is unreadable or not a regular file."}
        cur_rev = _revision_from_bytes(raw_bytes)
        if expected_revision is not None and str(expected_revision).strip() != cur_rev:
            return 409, {
                "ok": False,
                "error": "revision_conflict",
                "currentRevision": cur_rev,
                "message": "Target configuration changed on disk. Refresh and review again.",
            }

        state = _load_ownership_state(backup_root)
        installed_cmds: List[str] = []
        installed_entries_by_event: Dict[str, List[Dict[str, Any]]] = {}
        installed_matchers_by_event: Dict[str, List[Optional[str]]] = {}
        if clean_agent == "pi":
            if raw_bytes is not None:
                cur_sha = _sha256_bytes(raw_bytes)
                owned_sha = str((state.get("pi") or {}).get("installedSha256") or "")
                if not owned_sha or owned_sha != cur_sha:
                    return 409, {
                        "ok": False,
                        "error": "unowned_existing_file",
                        "currentRevision": cur_rev,
                        "message": "An existing Pi extension at this path is not tracked as unmodified Backread-owned content. Remove or back it up manually before installing.",
                    }
            next_text = _pi_extension_content(agent_lens_home=agent_lens_home)
            preview_text = next_text
        else:
            existing_obj: Dict[str, Any] = {}
            if raw_bytes is not None:
                try:
                    loaded = json.loads(raw_bytes.decode("utf-8"))
                    if not isinstance(loaded, dict):
                        return 400, {"ok": False, "error": "invalid_json_root", "message": "Existing config file is not a JSON object."}
                    existing_obj = loaded
                except (UnicodeDecodeError, ValueError) as exc:
                    return 400, {"ok": False, "error": "invalid_existing_json", "message": str(exc)}
            recorded_by_ev = _recorded_hooks_by_event(state.get(clean_agent), clean_agent)
            recorded_m = _recorded_matchers_by_event(state.get(clean_agent), clean_agent)
            desired = _claude_hook_entries(agent_lens_home) if clean_agent == "claude" else _codex_hook_entries(agent_lens_home)
            installed_cmds = _collect_desired_commands(desired)
            installed_entries_by_event = _expected_hooks_by_event(desired)
            installed_matchers_by_event = _expected_matchers_by_event(desired)
            next_obj = _merge_hooks_json(
                existing_obj,
                desired,
                recorded_by_event=recorded_by_ev,
                recorded_matchers=recorded_m,
            )
            next_text = json.dumps(next_obj, ensure_ascii=False, indent=2) + "\n"
            preview_text = _redacted_json_preview(existing_obj, desired)

        next_bytes = next_text.encode("utf-8")
        preview_digest = _sha256_bytes(next_bytes)[:16]
        if dry_run:
            return 200, {
                "ok": True,
                "dryRun": True,
                "agent": clean_agent,
                "targetPath": str(target),
                "displayPath": display_path(target, home),
                "revision": cur_rev,
                "previewDigest": preview_digest,
                "previewContent": preview_text,
            }

        def _assert_unchanged_before_replace() -> None:
            if _has_symlink_component(target, home):
                raise _RevisionConflictError("symlink")
            chk_bytes, chk_st = _read_exact_file(target)
            if chk_st not in ("ok", "absent") or _revision_from_bytes(chk_bytes) != cur_rev:
                raise _RevisionConflictError(_revision_from_bytes(chk_bytes) if chk_st in ("ok", "absent") else "unreadable")

        backup_path = _backup_bytes(raw_bytes, target, backup_root, f"install_{clean_agent}")
        try:
            _atomic_write_text(target, next_text, mode=0o600, pre_replace_check=_assert_unchanged_before_replace)
        except _RevisionConflictError as exc:
            return 409, {
                "ok": False,
                "error": "revision_conflict",
                "currentRevision": exc.current_revision,
                "message": "Target configuration changed externally before write completed. Refresh and retry.",
            }
        new_sha = _sha256_bytes(next_bytes)
        record: Dict[str, Any] = {
            "installedSha256": new_sha,
            "targetPath": str(target),
            "updatedAt": dt.datetime.now(tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if installed_cmds:
            record["installedCommands"] = installed_cmds
        if installed_entries_by_event:
            record["installedEntriesByEvent"] = installed_entries_by_event
        if installed_matchers_by_event:
            record["installedMatchersByEvent"] = installed_matchers_by_event
        _update_ownership_state(backup_root, clean_agent, record)
        return 200, {
            "ok": True,
            "dryRun": False,
            "installed": True,
            "agent": clean_agent,
            "targetPath": str(target),
            "displayPath": display_path(target, home),
            "revision": new_sha[:16],
            "backupPath": backup_path,
        }

    if dry_run:
        # Strictly read-only dry run: creates zero lock or state files
        raw_bytes, st = _read_exact_file(target)
        return _compute(raw_bytes, st)

    with _observer_target_lock(backup_root, clean_agent):
        if _has_symlink_component(target, home):
            return 400, {"ok": False, "error": "symlink_target_forbidden", "message": "Refusing to write through a symlinked target or parent directory."}
        raw_bytes, st = _read_exact_file(target)
        return _compute(raw_bytes, st)


def uninstall_observer(
    agent: str,
    *,
    home_dir: pathlib.Path,
    backup_root: pathlib.Path,
    agent_lens_home: Optional[pathlib.Path] = None,
    confirmed: bool = False,
    expected_revision: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Remove only Backread-owned observer entries, preserving user edits."""
    clean_agent = str(agent or "").strip().lower()
    if clean_agent not in VALID_OBSERVER_AGENTS:
        return 400, {"ok": False, "error": "unsupported_agent", "message": f"Unsupported agent: {agent!r}"}
    if not confirmed:
        return 400, {"ok": False, "error": "confirmation_required", "message": "Explicit user confirmation is required before modifying agent configuration."}
    if expected_revision is None or not str(expected_revision).strip():
        return 400, {"ok": False, "error": "missing_revision", "message": "expectedRevision is required before uninstalling observer hooks."}

    home = home_dir.expanduser()
    target = _target_for_agent(clean_agent, home)
    if _has_symlink_component(target, home) or backup_root.is_symlink():
        return 400, {"ok": False, "error": "symlink_target_forbidden", "message": "Refusing to modify a symlinked config or parent directory."}

    with _observer_target_lock(backup_root, clean_agent):
        if _has_symlink_component(target, home):
            return 400, {"ok": False, "error": "symlink_target_forbidden", "message": "Refusing to modify a symlinked config or parent directory."}
        raw_bytes, status = _read_exact_file(target)
        if status not in ("ok", "absent"):
            return 400, {"ok": False, "error": "unreadable_target", "message": "Target configuration is unreadable or not a regular file."}
        cur_rev = _revision_from_bytes(raw_bytes)
        if str(expected_revision).strip() != cur_rev:
            return 409, {
                "ok": False,
                "error": "revision_conflict",
                "currentRevision": cur_rev,
                "message": "Target configuration changed on disk. Refresh first.",
            }
        if raw_bytes is None:
            return 200, {"ok": True, "removed": 0, "agent": clean_agent, "backupPath": "", "revision": "absent"}

        state = _load_ownership_state(backup_root)
        if clean_agent == "pi":
            cur_sha = _sha256_bytes(raw_bytes)
            owned_sha = str((state.get("pi") or {}).get("installedSha256") or "")
            if not owned_sha or owned_sha != cur_sha:
                return 409, {
                    "ok": False,
                    "error": "user_modified_extension",
                    "currentRevision": cur_rev,
                    "message": "Refusing to delete Pi extension because it was modified after installation or is not tracked as Backread-owned.",
                }
            backup_path = _backup_bytes(raw_bytes, target, backup_root, f"uninstall_{clean_agent}")
            # Re-verify revision & ownership hash AFTER backup, immediately before unlink
            chk_bytes, chk_st = _read_exact_file(target)
            if _has_symlink_component(target, home) or chk_st != "ok" or chk_bytes is None or _revision_from_bytes(chk_bytes) != cur_rev or _sha256_bytes(chk_bytes) != owned_sha:
                return 409, {
                    "ok": False,
                    "error": "revision_conflict",
                    "currentRevision": _revision_from_bytes(chk_bytes) if chk_st in ("ok", "absent") else "unreadable",
                    "message": "Pi extension changed externally before uninstall completed. Refresh first.",
                }
            target.unlink()
            _update_ownership_state(backup_root, "pi", None)
            return 200, {"ok": True, "removed": 1, "agent": clean_agent, "backupPath": backup_path, "revision": "absent"}

        try:
            loaded = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(loaded, dict):
                return 400, {"ok": False, "error": "invalid_json_root"}
        except (UnicodeDecodeError, ValueError) as exc:
            return 400, {"ok": False, "error": "invalid_existing_json", "message": str(exc)}

        recorded_by_ev = _recorded_hooks_by_event(state.get(clean_agent), clean_agent)
        recorded_m = _recorded_matchers_by_event(state.get(clean_agent), clean_agent)
        if recorded_by_ev is not None:
            expected_by_event = recorded_by_ev
            expected_matchers_by_event = recorded_m
        else:
            desired_for_agent = (
                _claude_hook_entries(agent_lens_home)
                if clean_agent == "claude"
                else _codex_hook_entries(agent_lens_home)
            )
            expected_by_event = _expected_hooks_by_event(desired_for_agent)
            expected_matchers_by_event = _expected_matchers_by_event(desired_for_agent)
        next_obj, removed = _strip_hooks_json(
            loaded,
            expected_by_event=expected_by_event,
            expected_matchers_by_event=expected_matchers_by_event,
        )
        backup_path = ""
        if removed > 0:
            def _assert_unchanged_uninstall() -> None:
                if _has_symlink_component(target, home):
                    raise _RevisionConflictError("symlink")
                chk_bytes, chk_st = _read_exact_file(target)
                if chk_st != "ok" or _revision_from_bytes(chk_bytes) != cur_rev:
                    raise _RevisionConflictError(_revision_from_bytes(chk_bytes) if chk_st in ("ok", "absent") else "unreadable")

            backup_path = _backup_bytes(raw_bytes, target, backup_root, f"uninstall_{clean_agent}")
            next_text = json.dumps(next_obj, ensure_ascii=False, indent=2) + "\n"
            try:
                _atomic_write_text(target, next_text, mode=0o600, pre_replace_check=_assert_unchanged_uninstall)
            except _RevisionConflictError as exc:
                return 409, {
                    "ok": False,
                    "error": "revision_conflict",
                    "currentRevision": exc.current_revision,
                    "message": "Target configuration changed externally before uninstall write completed. Refresh first.",
                }
            _update_ownership_state(backup_root, clean_agent, None)
            new_rev = _revision_from_bytes(next_text.encode("utf-8"))
        else:
            new_rev = cur_rev
        return 200, {
            "ok": True,
            "removed": removed,
            "agent": clean_agent,
            "backupPath": backup_path,
            "revision": new_rev,
        }
