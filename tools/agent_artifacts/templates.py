"""Templates and non-destructive merge helpers for 4-CLI hook adapters and docs."""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

AGENTS_MD_START_MARKER = "<!-- agent-artifacts:start -->"
AGENTS_MD_END_MARKER = "<!-- agent-artifacts:end -->"

ANTIGRAVITY_HOOK_NAME = "workspace-artifact-gate"
ANTIGRAVITY_STOP_CMD = "python3 ../.agent-artifacts/bin/gate.py --adapter antigravity-stop"
CODEX_STOP_CMD = "python3 .agent-artifacts/bin/gate.py --adapter codex-stop"
CLAUDE_STOP_CMD = "python3 .agent-artifacts/bin/gate.py --adapter claude-stop"
CLAUDE_PLANS_DIR = ".agent-artifacts/claude-plans"

GIT_PRE_COMMIT_MARKER = "# agent-artifacts:pre-commit-hook"
GIT_LOCAL_EXCLUDE_START = "# agent-artifacts:local-exclude:start"
GIT_LOCAL_EXCLUDE_END = "# agent-artifacts:local-exclude:end"
GIT_HYBRID_GITIGNORE_HEADER = "# agent-artifacts:hybrid"


def merge_antigravity_hooks(existing: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Merge Antigravity hook-name-keyed `.agents/hooks.json` with flat Stop array."""
    doc: Dict[str, Any] = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
    doc[ANTIGRAVITY_HOOK_NAME] = {
        "enabled": True,
        "Stop": [
            {
                "type": "command",
                "command": ANTIGRAVITY_STOP_CMD,
                "timeout": 30,
            }
        ],
    }
    return doc


def _merge_stop_hook_list(existing_stop: Any, command: str, marker_token: str) -> List[Dict[str, Any]]:
    """Idempotently merge a Stop hook entry into Codex/Claude `hooks.Stop` list."""
    entries: List[Dict[str, Any]] = []
    if isinstance(existing_stop, list):
        entries = copy.deepcopy(existing_stop)

    new_handler = {
        "type": "command",
        "command": command,
        "timeout": 30,
    }
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        inner = entry.get("hooks")
        if not isinstance(inner, list):
            continue
        for idx, handler in enumerate(inner):
            if (
                isinstance(handler, dict)
                and isinstance(handler.get("command"), str)
                and "agent-artifacts/bin/gate.py" in handler["command"]
                and marker_token in handler["command"]
            ):
                inner[idx] = new_handler
                return entries

    entries.append({"hooks": [new_handler]})
    return entries


def merge_codex_hooks(existing: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Merge Codex `.codex/hooks.json` Stop hook preserving existing entries."""
    doc: Dict[str, Any] = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
    hooks = doc.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    hooks["Stop"] = _merge_stop_hook_list(hooks.get("Stop"), CODEX_STOP_CMD, "codex-stop")
    doc["hooks"] = hooks
    return doc


def merge_claude_settings(existing: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Merge Claude Code `.claude/settings.json` Stop hook and default plansDirectory."""
    doc: Dict[str, Any] = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
    hooks = doc.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    hooks["Stop"] = _merge_stop_hook_list(hooks.get("Stop"), CLAUDE_STOP_CMD, "claude-stop")
    doc["hooks"] = hooks
    if not doc.get("plansDirectory"):
        doc["plansDirectory"] = CLAUDE_PLANS_DIR
    return doc


def render_pi_extension_ts() -> str:
    """Render Pi 1.11.0 `.pi/extensions/artifact-gate.ts` using `agent_before_settle`."""
    return (
        'import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";\n'
        "\n"
        "// Managed by agent-artifacts init. Gates on agent_before_settle (never agent_end).\n"
        "export default function (pi: ExtensionAPI) {\n"
        "  let continuedThisRun = false;\n"
        "\n"
        '  pi.on("agent_start", () => {\n'
        "    continuedThisRun = false;\n"
        "  });\n"
        "\n"
        '  pi.on("agent_before_settle", async (event, ctx) => {\n'
        "    if (continuedThisRun) {\n"
        "      return;\n"
        "    }\n"
        '    const r = await pi.exec("python3", [\n'
        '      ".agent-artifacts/bin/gate.py",\n'
        '      "--adapter",\n'
        '      "pi-settle",\n'
        '      "--cwd",\n'
        "      ctx.cwd,\n"
        "    ]);\n"
        "    if (r.code !== 0) {\n"
        "      continuedThisRun = true;\n"
        '      const content = (r.stdout || "").trim() || (r.stderr || "").trim() || "Artifact gate blocked settle.";\n'
        "      return {\n"
        "        entries: [\n"
        "          ...event.entries,\n"
        "          {\n"
        '            type: "custom_message",\n'
        '            customType: "artifact-gate",\n'
        "            content,\n"
        "            display: false,\n"
        "          },\n"
        "        ],\n"
        "        continue: true,\n"
        "      };\n"
        "    }\n"
        "  });\n"
        "}\n"
    )


_SAFE_HOOK_BASENAME_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]*$")


def render_git_pre_commit_hook(*, chained_hook_name: Optional[str] = None) -> str:
    """Render `.git/hooks/pre-commit` script, chaining any prior hook."""
    if chained_hook_name is not None:
        if (
            not isinstance(chained_hook_name, str)
            or chained_hook_name in (".", "..")
            or not _SAFE_HOOK_BASENAME_RE.fullmatch(chained_hook_name)
        ):
            raise ValueError(f"Invalid chained_hook_name: {chained_hook_name!r}")

    lines = [
        "#!/bin/sh",
        GIT_PRE_COMMIT_MARKER,
        "set -eu",
        "",
        'HOOK_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"',
        'REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"',
        "",
    ]
    if chained_hook_name:
        lines.extend(
            [
                f'if [ -x "$HOOK_DIR/{chained_hook_name}" ]; then',
                '  _TMP_BASE="${TMPDIR:-/tmp}"',
                '  _TMP_BASE="${_TMP_BASE%/}"',
                '  case "$_TMP_BASE" in',
                '    "") _TMP_BASE="/tmp" ;;',
                '    -*) _TMP_BASE="./$_TMP_BASE" ;;',
                "  esac",
                '  _CHAIN_TMP="$(mktemp -d "$_TMP_BASE/agent-artifacts-pre-commit.XXXXXX" 2>/dev/null || mktemp -d "/tmp/agent-artifacts-pre-commit.XXXXXX" 2>/dev/null || true)"',
                '  if [ -z "$_CHAIN_TMP" ]; then',
                '    echo "agent-artifacts pre-commit: failed to create temp dir for chained hook" >&2',
                "    exit 1",
                "  fi",
                '  _cleanup_chain() { rm -rf -- "$_CHAIN_TMP" 2>/dev/null || true; }',
                "  trap '_cleanup_chain' EXIT",
                "  trap '_cleanup_chain; trap - HUP; kill -HUP $$' HUP",
                "  trap '_cleanup_chain; trap - INT; kill -INT $$' INT",
                "  trap '_cleanup_chain; trap - TERM; kill -TERM $$' TERM",
                f'  if ! ln -s -- "$HOOK_DIR/{chained_hook_name}" "$_CHAIN_TMP/pre-commit"; then',
                '    echo "agent-artifacts pre-commit: failed to symlink chained hook" >&2',
                "    exit 1",
                "  fi",
                "  _CHAIN_RC=0",
                '  "$_CHAIN_TMP/pre-commit" "$@" || _CHAIN_RC=$?',
                "  _cleanup_chain",
                "  trap - EXIT HUP INT TERM",
                '  if [ "$_CHAIN_RC" -ne 0 ]; then',
                '    exit "$_CHAIN_RC"',
                "  fi",
                "fi",
                "",
            ]
        )
    lines.extend(
        [
            'GATE_SCRIPT="$REPO_ROOT/.agent-artifacts/bin/gate.py"',
            'if [ -f "$GATE_SCRIPT" ]; then',
            '  python3 -B "$GATE_SCRIPT" --adapter git-pre-commit --workspace "$REPO_ROOT"',
            "fi",
            "",
        ]
    )
    return "\n".join(lines)


def render_hybrid_gitignore() -> str:
    """Render `.agent-artifacts/.gitignore` for hybrid git tracking mode."""
    return (
        f"{GIT_HYBRID_GITIGNORE_HEADER}\n"
        "deliverables/\n"
        "tasks/*/deliverables/\n"
        "evidence/\n"
        "bin/\n"
        "claude-plans/\n"
    )


def render_agents_md_block() -> str:
    """Render compact (< 1.5 KiB) cross-CLI workspace artifact contract block for AGENTS.md."""
    return (
        f"{AGENTS_MD_START_MARKER}\n"
        "## Workspace Artifacts Contract\n"
        "\n"
        "- Canonical shared state lives in `.agent-artifacts/` (`manifest.json`, `handoffs.jsonl`, `tasks/<task_id>/{spec.md,plan.md,deliverables/}`, `evidence/<task_id>/<run_id>.json`).\n"
        "- Before editing, read `.agent-artifacts/manifest.json` and the tail of `.agent-artifacts/handoffs.jsonl` to resume the active task without duplicating work.\n"
        "- Update canonical task deliverables in place; do not fork competing `.tmp/*-v2`/`-v3` copies.\n"
        "- Generate verification proof via `verify -- <cmd>` (never self-attest unverified passes) and record a structured `handoff` entry before finishing substantive edits.\n"
        "- Keep root `AGENTS.md` concise (< 8 KiB recommended; hard caps: 24 KB/file Antigravity, 32 KiB combined chain Codex).\n"
        f"{AGENTS_MD_END_MARKER}\n"
    )


def merge_agents_md(existing: str) -> Tuple[str, bool]:
    """Idempotently insert or update the marker-delimited contract block in AGENTS.md."""
    block = render_agents_md_block()
    if AGENTS_MD_START_MARKER in existing and AGENTS_MD_END_MARKER in existing:
        start_idx = existing.index(AGENTS_MD_START_MARKER)
        end_idx = existing.index(AGENTS_MD_END_MARKER, start_idx) + len(AGENTS_MD_END_MARKER)
        if end_idx < len(existing) and existing[end_idx] == "\n":
            end_idx += 1
        updated = existing[:start_idx] + block + existing[end_idx:]
        return updated, (updated != existing)
    if not existing.strip():
        updated = "# Workspace Agent Instructions\n\n" + block
        return updated, True
    sep = "\n" if existing.endswith("\n\n") else ("\n\n" if existing.endswith("\n") else "\n\n")
    updated = existing + sep + block
    return updated, True


def render_task_spec(
    task_id: str,
    title: str,
    deliverables: Mapping[str, str],
    created_at: str,
) -> str:
    """Render `.agent-artifacts/tasks/<task_id>/spec.md`."""
    heading = title.strip() if title.strip() else task_id
    lines = [
        f"# Task Spec: {heading}",
        "",
        f"- **Task ID**: `{task_id}`",
        f"- **Created**: `{created_at}`",
        "",
        "## Canonical Deliverables",
        "",
    ]
    if deliverables:
        for key, relpath in deliverables.items():
            lines.append(f"- `{key}`: `{relpath}`")
    else:
        lines.append(f"- `.agent-artifacts/tasks/{task_id}/deliverables/`")
    lines.extend(
        [
            "",
            "## Scope & Acceptance",
            "",
            "- Define concrete acceptance criteria and verification commands here.",
            "",
        ]
    )
    return "\n".join(lines)


def render_task_plan(task_id: str, title: str, created_at: str) -> str:
    """Render `.agent-artifacts/tasks/<task_id>/plan.md`."""
    heading = title.strip() if title.strip() else task_id
    return (
        f"# Task Plan: {heading}\n"
        "\n"
        f"- **Task ID**: `{task_id}`\n"
        f"- **Created**: `{created_at}`\n"
        "\n"
        "## Steps\n"
        "\n"
        "1. Inspect workspace state and confirm canonical deliverables.\n"
        "2. Implement changes and run verification via `agent-artifacts verify`.\n"
        "3. Record handoff via `agent-artifacts handoff`.\n"
    )


def format_json(obj: Any) -> str:
    """Pretty-print deterministic UTF-8 JSON with trailing newline."""
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
