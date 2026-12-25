"""Capability discovery for read-only terminal screen mirrors and host terminal focus."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
from typing import Any, Dict, List

from ..schema import scrub_sensitive_text


def _list_tmux_panes() -> List[Dict[str, Any]]:
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return []
    fmt = "#{pane_id}\t#{session_name}\t#{window_index}\t#{pane_index}\t#{pane_pid}\t#{pane_current_command}\t#{pane_current_path}\t#{pane_title}"
    try:
        proc = subprocess.run(
            [tmux_bin, "list-panes", "-a", "-F", fmt],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    panes: List[Dict[str, Any]] = []
    for raw_ln in proc.stdout.splitlines():
        parts = raw_ln.split("\t")
        if len(parts) < 8:
            continue
        pane_id, sess_name, win_idx, pane_idx, pid_s, cmd_s, cwd_s, title_s = parts[:8]
        if not pane_id.startswith("%"):
            continue
        panes.append(
            {
                "paneId": pane_id,
                "sessionName": scrub_sensitive_text(sess_name)[:64],
                "windowIndex": win_idx,
                "paneIndex": pane_idx,
                "pid": int(pid_s) if pid_s.isdigit() else None,
                "command": scrub_sensitive_text(cmd_s)[:64],
                "cwd": scrub_sensitive_text(cwd_s)[:256],
                "title": scrub_sensitive_text(title_s)[:120],
            }
        )
        if len(panes) >= 40:
            break
    return panes


def _app_installed_macos(app_name: str) -> bool:
    if sys.platform != "darwin":
        return False
    for base in (pathlib.Path("/Applications"), pathlib.Path("/System/Applications"), pathlib.Path.home() / "Applications"):
        if (base / f"{app_name}.app").is_dir():
            return True
    return False


def probe_bridge_capabilities(*, include_panes: bool = True) -> Dict[str, Any]:
    """Read-only probe of locally installed terminal mirror and focus adapters."""
    tmux_bin = shutil.which("tmux")
    panes = _list_tmux_panes() if (tmux_bin and include_panes) else []
    return {
        "ok": True,
        "zeroPtyOwnership": True,
        "keystrokeInjection": False,
        "adapters": {
            "tmux": {
                "installed": bool(tmux_bin),
                "mirrorSupported": bool(tmux_bin),
                "focusSupported": bool(tmux_bin),
                "activePaneCount": len(panes),
            },
            "terminalApp": {
                "installed": _app_installed_macos("Utilities/Terminal") or _app_installed_macos("Terminal"),
                "mirrorSupported": False,
                "focusSupported": sys.platform == "darwin",
            },
            "ghostty": {
                "installed": _app_installed_macos("Ghostty") or bool(shutil.which("ghostty")),
                "mirrorSupported": False,
                "focusSupported": _app_installed_macos("Ghostty"),
            },
            "iterm2": {
                "installed": _app_installed_macos("iTerm"),
                "mirrorSupported": False,
                "focusSupported": _app_installed_macos("iTerm"),
            },
        },
        "panes": panes,
    }
