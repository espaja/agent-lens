"""Stdlib-only local agent capability registry for Agent Lens.

Detects local availability of supported coding agents (`antigravity`, `claude`, `codex`)
using filesystem directory checks and `shutil.which` only — never spawns subprocesses.
"""

from __future__ import annotations

import os
import pathlib
import shutil
from typing import Any, Callable, Dict, List, Optional

AGENT_ORDER = ("antigravity", "claude", "codex")


def _is_bridged_dir(claude_skills_dir: pathlib.Path, agents_skills_dir: pathlib.Path) -> bool:
    """Return True if `claude_skills_dir` is a symlink pointing to `agents_skills_dir`."""
    try:
        if not claude_skills_dir.is_symlink():
            return False
        return os.path.realpath(str(claude_skills_dir)) == os.path.realpath(str(agents_skills_dir))
    except OSError:
        return False


def _dir_exists(path: pathlib.Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def detect_agent_capabilities(
    home_dir: Optional[pathlib.Path] = None,
    *,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    """Detect installed local coding agents and their canonical skill mount metadata.

    Detection uses strictly `shutil.which(...)` + existence checks on `~/.gemini`,
    `~/.claude`, and `~/.codex` (zero subprocess calls).
    """
    home = (home_dir or pathlib.Path.home()).expanduser()
    which = which_fn or shutil.which

    gemini_dir = home / ".gemini"
    claude_dir = home / ".claude"
    codex_dir = home / ".codex"
    global_agents_skills = home / ".agents" / "skills"
    global_claude_skills = claude_dir / "skills"

    ag_installed = _dir_exists(gemini_dir) or bool(which("agy") or which("antigravity"))
    claude_installed = _dir_exists(claude_dir) or bool(which("claude"))
    codex_installed = _dir_exists(codex_dir) or bool(which("codex"))

    claude_global_bridged = _is_bridged_dir(global_claude_skills, global_agents_skills)

    return [
        {
            "id": "antigravity",
            "label": "Antigravity",
            "installed": ag_installed,
            "installHint": "Not detected locally (~/.gemini or agy CLI).",
            "supportedScopes": ["global", "workspace", "subdir"],
            "targetPath": {
                "global": "~/.gemini/config/skills.json",
                "workspace": ".agents/skills/<slug>",
                "subdir": "<subdir>/.agents/skills/<slug>",
            },
            "sharedWith": None,
            "sharedScopes": [],
            "bridgedGlobal": False,
        },
        {
            "id": "claude",
            "label": "Claude Code",
            "installed": claude_installed,
            "installHint": "Not detected locally (~/.claude or claude CLI).",
            "supportedScopes": ["global", "workspace", "subdir"],
            "targetPath": {
                "global": (
                    "~/.agents/skills/<slug> (bridged from ~/.claude/skills)"
                    if claude_global_bridged
                    else "~/.claude/skills/<slug>"
                ),
                "workspace": ".claude/skills/<slug>",
                "subdir": "<subdir>/.claude/skills/<slug>",
            },
            "sharedWith": "antigravity" if claude_global_bridged else None,
            "sharedScopes": ["global"] if claude_global_bridged else [],
            "bridgedGlobal": claude_global_bridged,
        },
        {
            "id": "codex",
            "label": "Codex",
            "installed": codex_installed,
            "installHint": "Not detected locally (~/.codex or codex CLI).",
            "supportedScopes": ["global", "workspace", "subdir"],
            "targetPath": {
                "global": "~/.codex/skills/<slug>",
                "workspace": ".agents/skills/<slug>",
                "subdir": "<subdir>/.agents/skills/<slug>",
            },
            "sharedWith": "antigravity",
            "sharedScopes": ["workspace", "subdir"],
            "bridgedGlobal": False,
        },
    ]
