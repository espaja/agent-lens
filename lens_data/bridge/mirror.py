"""Read-only visible screen snapshot (tmux) and native terminal focus helpers.

Explicitly excludes arbitrary terminal keystroke injection (`send-keys`) per
security review (TOCTOU race + terminal UI spoofing).
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from ..schema import scrub_sensitive_text, ts_to_iso
from .capabilities import _list_tmux_panes

_PANE_ID_RE = re.compile(r"^%\d{1,8}$")
_MAX_SNAPSHOT_CHARS = 16 * 1024


def _canonical_path(raw: str) -> str:
    clean = str(raw or "").strip()
    if not clean or "\x00" in clean:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(clean)).rstrip("/")
    except OSError:
        return os.path.normpath(clean).rstrip("/")


def _pane_matches_cwd(pane_cwd: str, req_cwd: str) -> bool:
    p_norm = _canonical_path(pane_cwd)
    r_norm = _canonical_path(req_cwd)
    if not p_norm or not r_norm:
        return False
    return p_norm == r_norm or p_norm.startswith(r_norm + "/")


def _find_matching_panes_by_cwd(panes: List[Dict[str, Any]], req_cwd: str) -> List[Dict[str, Any]]:
    r_norm = _canonical_path(req_cwd)
    if not r_norm:
        return []
    exact = [p for p in panes if _canonical_path(str(p.get("cwd") or "")) == r_norm]
    if exact:
        return exact
    return [
        p
        for p in panes
        if (p_norm := _canonical_path(str(p.get("cwd") or ""))) and p_norm.startswith(r_norm + "/")
    ]


def capture_tmux_snapshot(
    pane_id: str = "",
    *,
    cwd: str = "",
    lines: int = 80,
) -> Tuple[int, Dict[str, Any]]:
    """Capture a bounded, scrubbed, transient VISIBLE-ONLY screen buffer from a verified tmux pane."""
    _ = lines  # Visible-screen-only capture ignores scrollback line counts by design (no history leakage)
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return 404, {"ok": False, "error": "tmux_not_installed", "message": "tmux is not installed on this host."}

    panes = _list_tmux_panes()
    target: Optional[Dict[str, Any]] = None
    clean_pane = str(pane_id or "").strip()
    clean_cwd = str(cwd or "").strip()

    if not clean_cwd:
        return 400, {
            "ok": False,
            "error": "cwd_required",
            "message": "Workspace cwd is required to verify terminal pane ownership before capture.",
        }

    if clean_pane:
        if not _PANE_ID_RE.fullmatch(clean_pane):
            return 400, {"ok": False, "error": "invalid_pane_id", "message": "paneId must match %<number>."}
        target = next((p for p in panes if p["paneId"] == clean_pane), None)
        if target is not None and not _pane_matches_cwd(str(target.get("cwd") or ""), clean_cwd):
            return 403, {
                "ok": False,
                "error": "pane_workspace_mismatch",
                "message": "Selected tmux pane does not belong to the requested workspace.",
            }
    else:
        matches = _find_matching_panes_by_cwd(panes, clean_cwd)
        if len(matches) > 1:
            return 409, {
                "ok": False,
                "error": "ambiguous_pane",
                "message": "Multiple active tmux panes share this workspace directory; select a specific paneId.",
                "candidates": matches,
            }
        target = matches[0] if matches else None

    if target is None:
        return 404, {"ok": False, "error": "pane_not_found", "message": "No matching active tmux pane found."}

    # Capture currently visible screen ONLY (no `-S -N` scrollback history)
    try:
        proc = subprocess.run(
            [tmux_bin, "capture-pane", "-p", "-t", target["paneId"]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=2.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 500, {"ok": False, "error": "capture_failed", "message": str(exc)[:200]}

    if proc.returncode != 0:
        return 409, {"ok": False, "error": "pane_unavailable", "message": (proc.stderr or "Pane no longer available").strip()[:200]}

    scrubbed = scrub_sensitive_text(proc.stdout or "")
    truncated = len(scrubbed) > _MAX_SNAPSHOT_CHARS
    if truncated:
        scrubbed = scrubbed[-_MAX_SNAPSHOT_CHARS:]

    return 200, {
        "ok": True,
        "readOnlyMirror": True,
        "visibleOnly": True,
        "transient": True,
        "capturedAt": ts_to_iso(time.time()),
        "pane": target,
        "truncated": truncated,
        "content": scrubbed,
    }


def _is_macos_app_running(app_name: str) -> bool:
    osascript = shutil.which("osascript")
    if not osascript:
        return False
    try:
        proc = subprocess.run(
            [osascript, "-e", f'application "{app_name}" is running'],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip().lower() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def focus_host_terminal(
    *,
    adapter: str = "auto",
    pane_id: str = "",
    cwd: str = "",
) -> Tuple[int, Dict[str, Any]]:
    """Bring an existing verified host terminal window/pane to the foreground (read-only focus)."""
    clean_adapter = str(adapter or "auto").strip().lower()
    clean_pane = str(pane_id or "").strip()
    clean_cwd = str(cwd or "").strip()

    if clean_adapter in ("auto", "tmux") and clean_pane:
        if not clean_cwd:
            return 400, {
                "ok": False,
                "error": "cwd_required",
                "message": "Workspace cwd is required when focusing a specific tmux pane.",
            }
        if not _PANE_ID_RE.fullmatch(clean_pane):
            return 400, {"ok": False, "error": "invalid_pane_id", "message": "paneId must match %<number>."}
        tmux_bin = shutil.which("tmux")
        if not tmux_bin:
            return 404, {"ok": False, "error": "tmux_not_installed"}
        panes = _list_tmux_panes()
        match = next((p for p in panes if p["paneId"] == clean_pane), None)
        if match is None:
            return 404, {"ok": False, "error": "pane_not_found"}
        if not _pane_matches_cwd(str(match.get("cwd") or ""), clean_cwd):
            return 403, {
                "ok": False,
                "error": "pane_workspace_mismatch",
                "message": "Selected tmux pane does not belong to the requested workspace.",
            }
        try:
            w_proc = subprocess.run([tmux_bin, "select-window", "-t", clean_pane], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=2.0, check=False)
            p_proc = subprocess.run([tmux_bin, "select-pane", "-t", clean_pane], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=2.0, check=False)
            if w_proc.returncode != 0 or p_proc.returncode != 0:
                err_msg = (w_proc.stderr or p_proc.stderr or "Failed to focus tmux pane").strip()[:200]
                return 409, {"ok": False, "error": "focus_failed", "message": err_msg}
            return 200, {"ok": True, "adapter": "tmux", "pane": match, "focused": True}
        except (OSError, subprocess.SubprocessError) as exc:
            return 500, {"ok": False, "error": "focus_failed", "message": str(exc)[:200]}

    if sys.platform != "darwin":
        return 400, {"ok": False, "error": "unsupported_platform", "message": "Native app focus is only supported on macOS or tmux."}

    app_map = {
        "ghostty": "Ghostty",
        "iterm2": "iTerm",
        "terminal": "Terminal",
        "terminalapp": "Terminal",
    }
    candidates = [app_map[clean_adapter]] if clean_adapter in app_map else ["Ghostty", "iTerm", "Terminal"]
    running_app = next((cand for cand in candidates if _is_macos_app_running(cand)), None)
    if not running_app:
        return 404, {
            "ok": False,
            "error": "terminal_not_running",
            "message": "No running supported terminal application found to focus.",
        }

    osascript = shutil.which("osascript")
    if not osascript:
        return 500, {"ok": False, "error": "osascript_not_available"}
    try:
        proc = subprocess.run(
            [osascript, "-e", f'tell application "{running_app}" to activate'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode != 0:
            return 500, {"ok": False, "error": "focus_failed", "message": (proc.stderr or "Failed to focus running terminal").strip()[:200]}
        return 200, {"ok": True, "adapter": running_app.lower(), "appName": running_app, "focused": True}
    except (OSError, subprocess.SubprocessError) as exc:
        return 500, {"ok": False, "error": "focus_failed", "message": str(exc)[:200]}
