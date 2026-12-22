#!/usr/bin/env python3
"""Antigravity PreToolUse mechanical guardrail for Agent Lens (.agents/hooks.json).

Reads Antigravity camelCase toolCall JSON from stdin and emits:
  {"decision": "allow"}
  {"decision": "deny", "reason": "..."}
  {"decision": "force_ask", "reason": "..."}

Interactive TTY invocations exit 0 immediately so manual shell runs never hang.
"""

from __future__ import annotations

import json
import os
import pathlib
import pwd
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

_BYPASS_GIT_RE = re.compile(
    r"(?:^|[;&|]\s*|\s)git\s+(?:-C\s+\S+\s+|-c\s+\S+\s+)*"
    r"(?:"
    r"commit\b[^;&|]*(?:\s--no-verify\b|\s-[a-zA-Z]*n[a-zA-Z]*\b)"
    r"|push\b[^;&|]*(?:\s--force\b|\s--force-with-lease\b|\s-f\b)"
    r"|reset\b[^;&|]*\s--hard\b"
    r")"
)
_READ_ONLY_TOOLS = frozenset(
    {
        "view_file",
        "read_file",
        "list_dir",
        "find_by_name",
        "grep_search",
        "view_file_outline",
        "view_code_item",
        "lookup_skills",
        "get_skill_resources",
    }
)
_BRAIN_APP_SUBDIRS = ("antigravity", "antigravity-cli", "antigravity-ide")


def _emit(decision: str, reason: str = "") -> int:
    payload: Dict[str, str] = {"decision": decision}
    if reason:
        payload["reason"] = reason[:800]
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def _unquote_arg(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    s = value.strip()
    if not s:
        return ""
    if s[0] in ('"', "{", "[", "t", "f", "n") or s[0].isdigit():
        try:
            return json.loads(s)
        except ValueError:
            return value
    return value


def _resolve_repo_root(cwd_hint: str) -> pathlib.Path:
    start = pathlib.Path(cwd_hint).expanduser() if cwd_hint else pathlib.Path.cwd()
    probe = start if start.is_dir() else start.parent
    try:
        proc = subprocess.run(
            ["git", "-C", str(probe), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return pathlib.Path(os.path.realpath(proc.stdout.strip()))
    except (OSError, subprocess.SubprocessError):
        return pathlib.Path(os.path.realpath(str(probe)))
    return pathlib.Path(os.path.realpath(str(probe)))


def _is_within(target_real: str, root_real: str) -> bool:
    norm = root_real.rstrip(os.sep)
    return target_real == norm or target_real.startswith(norm + os.sep)


def _candidate_homes() -> List[pathlib.Path]:
    homes: List[pathlib.Path] = []
    env_home = os.environ.get("HOME", "").strip()
    if env_home:
        homes.append(pathlib.Path(env_home).expanduser())
    try:
        pw_home = pwd.getpwuid(os.getuid()).pw_dir
        if pw_home:
            homes.append(pathlib.Path(pw_home))
    except KeyError:
        return homes
    out: List[pathlib.Path] = []
    seen = set()
    for h in homes:
        key = os.path.realpath(str(h))
        if key not in seen:
            seen.add(key)
            out.append(pathlib.Path(key))
    return out


def _protected_host_dirs(repo_root: pathlib.Path) -> Tuple[List[str], List[str]]:
    repo_real = os.path.realpath(str(repo_root))
    dirs: List[str] = []
    brain_roots: List[str] = []
    for h in _candidate_homes():
        for sub in (".gemini", ".claude", ".codex", ".agents"):
            cand = os.path.realpath(str(h / sub))
            if not _is_within(cand, repo_real):
                dirs.append(cand)
        for app_sub in _BRAIN_APP_SUBDIRS:
            b_cand = os.path.realpath(str(h / ".gemini" / app_sub / "brain"))
            if not _is_within(b_cand, repo_real):
                brain_roots.append(b_cand)
    return dirs, brain_roots


def _is_allowed_runtime_brain_artifact(resolved_path: str, brain_roots: Sequence[str]) -> bool:
    for broot in brain_roots:
        if _is_within(resolved_path, broot) and resolved_path != broot:
            rel = os.path.relpath(resolved_path, broot).replace("\\", "/")
            parts = [p for p in rel.split("/") if p and p != "."]
            if len(parts) >= 2 and ".system_generated" not in parts and ".." not in parts:
                return True
    return False


def _load_protected_paths(repo_root: pathlib.Path) -> Tuple[str, ...]:
    manifest_path = repo_root / ".harness" / "manifest.json"
    paths: List[str] = [".harness", ".agents/hooks.json"]
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            raw_list = data.get("protected_paths") if isinstance(data, dict) else None
            if isinstance(raw_list, list):
                for entry in raw_list:
                    if isinstance(entry, str) and entry.strip():
                        paths.append(entry.strip().rstrip("/"))
        except (OSError, ValueError):
            paths.append("tests")
    extra_raw = os.environ.get("GATE_PROTECTED_PATHS", "").strip()
    if extra_raw.startswith("["):
        try:
            parsed = json.loads(extra_raw)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, str) and item.strip():
                        paths.append(item.strip().rstrip("/"))
        except ValueError:
            paths.append(".harness")
    return tuple(dict.fromkeys(p for p in paths if p))


def _resolve_target_path(raw_path: str, base_dir: pathlib.Path) -> Optional[str]:
    cleaned = raw_path.strip()
    if not cleaned:
        return None
    p = pathlib.Path(cleaned).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return os.path.realpath(str(p))


def _matches_rel_prefix(rel_posix: str, prefixes: Sequence[str]) -> Optional[str]:
    for pref in prefixes:
        norm = pref.strip().replace("\\", "/").rstrip("/")
        if not norm:
            continue
        if rel_posix == norm or rel_posix.startswith(norm + "/"):
            return norm
    return None


def main() -> int:
    if sys.stdin.isatty() and not os.environ.get("AGENT_LENS_HOOK_FORCE"):
        return 0

    raw_stdin = sys.stdin.read()
    if not raw_stdin.strip():
        return _emit("allow")

    try:
        event = json.loads(raw_stdin)
    except ValueError:
        return _emit("allow")

    if not isinstance(event, dict):
        return _emit("allow")

    cwd_str = str(event.get("cwd") or os.getcwd())
    repo_root = _resolve_repo_root(cwd_str)
    repo_real = os.path.realpath(str(repo_root))
    base_dir = pathlib.Path(cwd_str) if cwd_str else repo_root

    tool_call = event.get("toolCall")
    if not isinstance(tool_call, dict):
        tool_call = {
            "name": event.get("tool_name") or event.get("toolName") or "",
            "args": event.get("tool_input") or event.get("args") or {},
        }

    tool_name = str(tool_call.get("name") or "").strip()
    bare_tool = (tool_name.split(":", 1)[1] if ":" in tool_name else tool_name).strip().lower()
    if bare_tool in _READ_ONLY_TOOLS:
        return _emit("allow")

    raw_args = tool_call.get("args")
    args: Dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

    host_dirs, brain_roots = _protected_host_dirs(repo_root)
    is_bounty_strict = bool(
        os.environ.get("AGENT_LENS_NONINTERACTIVE", "").strip()
        or (
            os.environ.get("BOUNTY_FILE", "").strip()
            and os.environ.get("BOUNTY_MODE", "deliver").strip() != "explore"
        )
    )

    # 1. Inspect shell commands (run_command / bash)
    if "run_command" in bare_tool or bare_tool in ("bash", "sh", "execute_command"):
        cmd_line = str(
            _unquote_arg(
                args.get("CommandLine")
                or args.get("command")
                or args.get("cmd")
                or ""
            )
        )
        if _BYPASS_GIT_RE.search(cmd_line) and not os.environ.get("AGENT_LENS_ALLOW_GIT_BYPASS"):
            return _emit(
                "deny",
                "Blocked destructive or gate-bypassing git flag (--no-verify / -n / --force / reset --hard). "
                "Run commits through the canonical pre-commit merge gate.",
            )
        for host_token in ("~/.gemini/", "$HOME/.gemini/", "~/.claude/", "$HOME/.claude/", "~/.codex/", "$HOME/.codex/"):
            if host_token in cmd_line and any(op in cmd_line for op in (">", "rm ", "mv ", "cp ", "tee ", "sed -i")):
                return _emit(
                    "deny",
                    f"Direct shell mutation of host agent directory ({host_token}) is forbidden by AGENTS.md.",
                )
        return _emit("allow")

    # 2. Inspect file-writing tools
    target_candidates: List[str] = []
    for key in ("TargetFile", "Path", "AbsolutePath", "path", "file_path", "target_file"):
        if key in args and args[key] is not None:
            val = _unquote_arg(args[key])
            if isinstance(val, str) and val.strip():
                target_candidates.append(val)

    protected_paths = _load_protected_paths(repo_root)

    for raw_target in target_candidates:
        resolved = _resolve_target_path(raw_target, base_dir)
        if not resolved:
            continue

        if not _is_allowed_runtime_brain_artifact(resolved, brain_roots):
            for hdir in host_dirs:
                if _is_within(resolved, hdir):
                    return _emit(
                        "deny",
                        "Direct writes to host global agent directories (~/.gemini, ~/.claude, ~/.codex, ~/.agents) are forbidden.",
                    )

        if _is_within(resolved, repo_real) and resolved != repo_real:
            rel_posix = os.path.relpath(resolved, repo_real).replace("\\", "/")
            hit_protected = _matches_rel_prefix(rel_posix, protected_paths)
            if hit_protected:
                if is_bounty_strict:
                    return _emit(
                        "deny",
                        f"Protected path '{rel_posix}' is locked read-only in non-interactive/bounty mode.",
                    )
                if rel_posix.startswith(".harness/") or rel_posix == ".harness" or rel_posix == ".agents/hooks.json":
                    return _emit(
                        "force_ask",
                        f"Modifying Outer Harness guardrail file '{rel_posix}'. Please confirm if intentional.",
                    )

    return _emit("allow")


if __name__ == "__main__":
    sys.exit(main())
