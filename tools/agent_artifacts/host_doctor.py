"""Read-only host/workspace doctor and safe backup-first sync-global convergence."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .gate import evaluate_gate
from .schema import (
    ANTIGRAVITY_RULE_MAX_BYTES,
    ARTIFACT_DIR_NAME,
    CODEX_PROJECT_DOC_MAX_BYTES,
    HANDOFFS_FILENAME,
    MANIFEST_FILENAME,
    RECOMMENDED_AGENTS_MD_MAX_BYTES,
    atomic_write_text,
    contains_secret,
    utc_now_compact,
    verify_evidence_record,
)
from .templates import ANTIGRAVITY_HOOK_NAME, format_json
from .workspace import inspect_git_repo

_CODEX_PROJECT_DOC_MAX_RE = re.compile(r"^\s*project_doc_max_bytes\s*=\s*(\d+)\s*(?:#.*)?$")
_TOML_PATH_RE = re.compile(r"""^\s*path\s*=\s*(?:"((?:[^"\\]|\\.)*)"|'([^']*)')\s*(?:#.*)?$""")
_TOML_ENABLED_RE = re.compile(r"^\s*enabled\s*=\s*(true|false)\s*(?:#.*)?$", re.IGNORECASE)
_CLAUDE_IMPORT_AGENTS_RE = re.compile(r"(?m)^\s*@(?:\./)?AGENTS\.md\b")

_DEFAULT_GLOBAL_RULES_STUB = (
    "# Global Agent Engineering Guardrails\n"
    "\n"
    "- Keep session discovery and diagnostics read-only.\n"
    "- Use `.agent-artifacts/` when present for shared multi-agent tasks, evidence, and handoffs.\n"
    "- Never write credentials, tokens, or raw internal IPv4 addresses into repository files.\n"
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _find_binary(name: str, home: Path) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    extra_candidates: List[Path] = [
        home / ".local" / "bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
        Path("/usr/bin") / name,
    ]
    nvm_node = home / ".nvm" / "versions" / "node"
    if nvm_node.is_dir():
        try:
            ver_dirs = sorted(
                (p for p in nvm_node.iterdir() if p.is_dir() and (p / "bin" / name).is_file()),
                key=lambda p: tuple(int(x) for x in re.findall(r"\d+", p.name)) or (0,),
                reverse=True,
            )
            for vd in ver_dirs:
                extra_candidates.append(vd / "bin" / name)
        except OSError:
            extra_candidates = extra_candidates
    for cand in extra_candidates:
        try:
            if cand.is_file() and os.access(str(cand), os.X_OK):
                return str(cand)
        except OSError:
            continue
    return None


def _probe_binary_version(binary_path: Optional[str]) -> Dict[str, Any]:
    if not binary_path:
        return {"installed": False, "path": None, "version": None}
    version_txt: Optional[str] = None
    try:
        proc = subprocess.run(
            [binary_path, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=2.5,
            check=False,
        )
        raw = (proc.stdout or proc.stderr).decode("utf-8", errors="replace").strip()
        if raw:
            version_txt = raw.splitlines()[0].strip()[:120]
    except (OSError, subprocess.TimeoutExpired):
        version_txt = None
    return {"installed": True, "path": binary_path, "version": version_txt}


def _inspect_rule_file(path: Path) -> Dict[str, Any]:
    is_link = path.is_symlink()
    link_target: Optional[str] = None
    if is_link:
        try:
            link_target = os.readlink(str(path))
        except OSError:
            link_target = None
    exists = path.exists()
    resolved: Optional[str] = None
    size_bytes: Optional[int] = None
    digest: Optional[str] = None
    if exists and path.is_file():
        try:
            resolved = os.path.realpath(str(path))
            raw = path.read_bytes()
            size_bytes = len(raw)
            digest = _sha256_bytes(raw)
        except OSError:
            resolved = None
    return {
        "path": str(path),
        "exists": exists,
        "isSymlink": is_link,
        "brokenSymlink": is_link and not exists,
        "linkTarget": link_target,
        "resolvedPath": resolved,
        "bytes": size_bytes,
        "sha256": digest,
    }


def _parse_codex_config(config_path: Path, home: Path) -> Dict[str, Any]:
    """Read-only parser for Codex `config.toml` `[[skills.config]]` and `project_doc_max_bytes`."""
    result: Dict[str, Any] = {
        "configPath": str(config_path),
        "exists": config_path.is_file(),
        "projectDocMaxBytes": CODEX_PROJECT_DOC_MAX_BYTES,
        "skillConfigs": [],
        "staleSkillPaths": [],
    }
    if not config_path.is_file():
        return result
    try:
        lines = config_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result

    blocks = _locate_codex_skill_blocks(lines)
    for line in lines:
        m_cap = _CODEX_PROJECT_DOC_MAX_RE.match(line)
        if m_cap:
            result["projectDocMaxBytes"] = int(m_cap.group(1))
            break

    codex_dir = config_path.parent
    for blk in blocks:
        raw_path = blk.get("path", "")
        if not raw_path:
            continue
        expanded = raw_path
        if expanded.startswith("~/"):
            expanded = str(home / expanded[2:])
        p = Path(expanded)
        if not p.is_absolute():
            p = codex_dir / p
        exists = p.exists()
        entry = {
            "path": raw_path,
            "resolvedPath": str(p),
            "enabled": blk.get("enabled"),
            "exists": exists,
            "startLine": blk["start"] + 1,
            "endLine": blk["end"],
        }
        result["skillConfigs"].append(entry)
        if not exists:
            result["staleSkillPaths"].append(raw_path)
    return result


def _locate_codex_skill_blocks(lines: Sequence[str]) -> List[Dict[str, Any]]:
    """Locate exact `[start, end)` 0-indexed line spans of `[[skills.config]]` blocks."""
    blocks: List[Dict[str, Any]] = []
    n = len(lines)
    i = 0
    while i < n:
        stripped = lines[i].strip()
        if stripped == "[[skills.config]]":
            start = i
            j = i + 1
            path_val = ""
            enabled_val: Optional[bool] = None
            last_kv_line = i
            saw_blank_after_kv = False
            while j < n:
                s = lines[j].strip()
                if s.startswith("["):
                    break
                if not s:
                    saw_blank_after_kv = True
                    j += 1
                    continue
                if s.startswith("#"):
                    if saw_blank_after_kv:
                        # Standalone comment for next section; keep it intact!
                        break
                    j += 1
                    continue
                saw_blank_after_kv = False
                m_path = _TOML_PATH_RE.match(lines[j])
                if m_path:
                    raw = m_path.group(1) if m_path.group(1) is not None else (m_path.group(2) or "")
                    path_val = raw.replace('\\"', '"').replace("\\\\", "\\")
                m_en = _TOML_ENABLED_RE.match(lines[j])
                if m_en:
                    enabled_val = m_en.group(1).lower() == "true"
                last_kv_line = j
                j += 1
            # Consume at most one trailing blank line right after the block
            end = last_kv_line + 1
            if end < n and not lines[end].strip():
                end += 1
            blocks.append(
                {
                    "start": start,
                    "end": end,
                    "path": path_val,
                    "enabled": enabled_val,
                }
            )
            i = j
        else:
            i += 1
    return blocks


def _parse_pi_trust(trust_path: Path, workspace: Path) -> Dict[str, Any]:
    """Read-only check whether `workspace` is covered by `~/.pi/agent/trust.json`."""
    ws_real = os.path.realpath(str(workspace))
    info: Dict[str, Any] = {
        "trustPath": str(trust_path),
        "exists": trust_path.is_file(),
        "trustedDirs": [],
        "workspaceTrusted": False,
        "matchedEntry": None,
    }
    if not trust_path.is_file():
        return info
    try:
        raw = json.loads(trust_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        info["parseError"] = "Invalid JSON in trust.json"
        return info

    trusted_entries: List[str] = []
    if isinstance(raw, dict):
        # Pi 1.11.0 native schema: { "/abs/dir": true }
        for key, val in raw.items():
            if isinstance(key, str) and val is True:
                trusted_entries.append(key)
        # Fallback if nested under a list key
        for list_key in ("trusted", "directories", "paths"):
            if isinstance(raw.get(list_key), list):
                for item in raw[list_key]:
                    if isinstance(item, str):
                        trusted_entries.append(item)
    elif isinstance(raw, list):
        trusted_entries.extend(item for item in raw if isinstance(item, str))

    info["trustedDirs"] = trusted_entries
    for entry in trusted_entries:
        entry_real = os.path.realpath(os.path.expanduser(entry))
        if ws_real == entry_real or ws_real.startswith(entry_real + os.sep):
            info["workspaceTrusted"] = True
            info["matchedEntry"] = entry
            break
    return info


def _claude_instruction_files_mode(home: Path, workspace: Path) -> str:
    """Read `pluginConfigs["cc-plugin-agents-md@builtin"].options.instructionFiles` if set."""
    for cfg in (workspace / ".claude" / "settings.json", home / ".claude" / "settings.json"):
        if not cfg.is_file():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        pc = data.get("pluginConfigs")
        if isinstance(pc, dict):
            plugin = pc.get("cc-plugin-agents-md@builtin")
            if isinstance(plugin, dict):
                opts = plugin.get("options")
                if isinstance(opts, dict) and isinstance(opts.get("instructionFiles"), str):
                    return opts["instructionFiles"]
    return "claude-md-or-agents-md"


def _audit_claude_shadowing(workspace: Path, home: Path, git_toplevel: str) -> Dict[str, Any]:
    """Detect CLAUDE.md / CLAUDE.local.md silently suppressing AGENTS.md in Claude Code v2.1.277+."""
    root = Path(git_toplevel).resolve() if git_toplevel else workspace.resolve()
    ws = workspace.resolve()
    mode = _claude_instruction_files_mode(home, ws)
    agents_exists = (ws / "AGENTS.md").is_file() or (root / "AGENTS.md").is_file()
    shadowing_files: List[str] = []

    dirs_to_check: List[Path] = []
    cur = ws
    while True:
        dirs_to_check.append(cur)
        if cur == root or cur.parent == cur:
            break
        cur = cur.parent

    for d in dirs_to_check:
        for rel_name in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md"):
            cand = d / rel_name
            if not cand.is_file():
                continue
            # Symlink to AGENTS.md does not shadow
            try:
                if cand.is_symlink() and Path(os.path.realpath(str(cand))).name == "AGENTS.md":
                    continue
                content = cand.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _CLAUDE_IMPORT_AGENTS_RE.search(content):
                continue
            shadowing_files.append(str(cand))

    risk = bool(agents_exists and shadowing_files and mode != "claude-md-and-agents-md")
    return {
        "instructionFilesMode": mode,
        "agentsMdPresent": agents_exists,
        "shadowingFiles": shadowing_files,
        "shadowingRisk": risk,
    }


def _audit_agents_md_budgets(workspace: Path, git_toplevel: str, codex_max_bytes: int) -> Dict[str, Any]:
    ws = workspace.resolve()
    root = Path(git_toplevel).resolve() if git_toplevel else ws
    dirs: List[Path] = []
    cur = ws
    while True:
        dirs.append(cur)
        if cur == root or cur.parent == cur:
            break
        cur = cur.parent
    dirs.reverse()

    files: List[Dict[str, Any]] = []
    chain_bytes = 0
    for d in dirs:
        override = d / "AGENTS.override.md"
        agents = d / "AGENTS.md"
        chosen = override if override.is_file() else (agents if agents.is_file() else None)
        if chosen is not None:
            try:
                sz = chosen.stat().st_size
            except OSError:
                continue
            chain_bytes += sz
            files.append(
                {
                    "path": str(chosen),
                    "bytes": sz,
                    "exceedsAntigravityCap": sz > ANTIGRAVITY_RULE_MAX_BYTES,
                    "exceedsRecommended": sz > RECOMMENDED_AGENTS_MD_MAX_BYTES,
                }
            )

    return {
        "files": files,
        "chainBytes": chain_bytes,
        "antigravityPerFileCap": ANTIGRAVITY_RULE_MAX_BYTES,
        "codexChainCap": codex_max_bytes,
        "recommendedSoftCap": RECOMMENDED_AGENTS_MD_MAX_BYTES,
        "exceedsAntigravityCap": any(f["exceedsAntigravityCap"] for f in files),
        "exceedsCodexChainCap": chain_bytes > codex_max_bytes,
    }


def _audit_workspace_hooks(workspace: Path, is_git_repo: bool, git_dir: str) -> Dict[str, Any]:
    # 1. Antigravity `.agents/hooks.json`
    agy_path = workspace / ".agents" / "hooks.json"
    agy_ok = False
    if agy_path.is_file():
        try:
            d = json.loads(agy_path.read_text(encoding="utf-8"))
            entry = d.get(ANTIGRAVITY_HOOK_NAME) if isinstance(d, dict) else None
            agy_ok = bool(
                isinstance(entry, dict)
                and entry.get("enabled") is True
                and isinstance(entry.get("Stop"), list)
                and any(
                    isinstance(h, dict) and "antigravity-stop" in str(h.get("command", ""))
                    for h in entry["Stop"]
                )
            )
        except (OSError, json.JSONDecodeError):
            agy_ok = False

    # 2. Codex `.codex/hooks.json`
    codex_path = workspace / ".codex" / "hooks.json"
    codex_ok = False
    if codex_path.is_file():
        try:
            d = json.loads(codex_path.read_text(encoding="utf-8"))
            stops = d.get("hooks", {}).get("Stop", []) if isinstance(d, dict) and isinstance(d.get("hooks"), dict) else []
            codex_ok = any(
                isinstance(g, dict)
                and isinstance(g.get("hooks"), list)
                and any(isinstance(h, dict) and "codex-stop" in str(h.get("command", "")) for h in g["hooks"])
                for g in stops
            )
        except (OSError, json.JSONDecodeError):
            codex_ok = False

    # 3. Claude `.claude/settings.json`
    claude_path = workspace / ".claude" / "settings.json"
    claude_ok = False
    claude_plans_dir: Optional[str] = None
    if claude_path.is_file():
        try:
            d = json.loads(claude_path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                if isinstance(d.get("plansDirectory"), str):
                    claude_plans_dir = d["plansDirectory"]
                stops = d.get("hooks", {}).get("Stop", []) if isinstance(d.get("hooks"), dict) else []
                claude_ok = any(
                    isinstance(g, dict)
                    and isinstance(g.get("hooks"), list)
                    and any(isinstance(h, dict) and "claude-stop" in str(h.get("command", "")) for h in g["hooks"])
                    for g in stops
                )
        except (OSError, json.JSONDecodeError):
            claude_ok = False

    # 4. Pi `.pi/extensions/artifact-gate.ts`
    pi_path = workspace / ".pi" / "extensions" / "artifact-gate.ts"
    pi_ok = False
    pi_uses_agent_end = False
    if pi_path.is_file():
        try:
            txt = pi_path.read_text(encoding="utf-8", errors="replace")
            pi_ok = "agent_before_settle" in txt and "pi-settle" in txt
            pi_uses_agent_end = 'pi.on("agent_end"' in txt or "pi.on('agent_end'" in txt
        except OSError:
            pi_ok = False

    # 5. Git pre-commit
    git_hook_ok: Optional[bool] = None
    git_hook_path: Optional[str] = None
    if is_git_repo and git_dir:
        hook_p = Path(git_dir) / "hooks" / "pre-commit"
        git_hook_path = str(hook_p)
        if hook_p.is_file() and os.access(str(hook_p), os.X_OK):
            try:
                txt = hook_p.read_text(encoding="utf-8", errors="replace")
                git_hook_ok = "git-pre-commit" in txt
            except OSError:
                git_hook_ok = False
        else:
            git_hook_ok = False

    return {
        "antigravity": {"path": str(agy_path), "configured": agy_ok},
        "codex": {"path": str(codex_path), "configured": codex_ok},
        "claude": {"path": str(claude_path), "configured": claude_ok, "plansDirectory": claude_plans_dir},
        "pi": {"path": str(pi_path), "configured": pi_ok, "usesDeprecatedAgentEnd": pi_uses_agent_end},
        "gitPreCommit": {"path": git_hook_path, "configured": git_hook_ok, "isGitRepo": is_git_repo},
    }


def _audit_workspace_artifacts(workspace: Path) -> Dict[str, Any]:
    art = workspace / ARTIFACT_DIR_NAME
    manifest_path = art / MANIFEST_FILENAME
    handoffs_path = art / HANDOFFS_FILENAME
    gate_path = art / "bin" / "gate.py"
    initialized = manifest_path.is_file()
    info: Dict[str, Any] = {
        "initialized": initialized,
        "manifestPath": str(manifest_path),
        "standaloneGatePresent": gate_path.is_file(),
        "handoffLines": 0,
        "malformedHandoffLines": 0,
        "secretHandoffLines": 0,
        "evidenceTotal": 0,
        "evidenceValid": 0,
        "evidenceTampered": 0,
    }
    if not initialized:
        return info

    if handoffs_path.is_file():
        for raw_line in handoffs_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw_line.strip()
            if not s:
                continue
            info["handoffLines"] += 1
            if contains_secret(s):
                info["secretHandoffLines"] += 1
            try:
                rec = json.loads(s)
                if not isinstance(rec, dict) or rec.get("schemaVersion") != 1:
                    info["malformedHandoffLines"] += 1
            except json.JSONDecodeError:
                info["malformedHandoffLines"] += 1

    ev_root = art / "evidence"
    if ev_root.is_dir():
        for ev_file in sorted(ev_root.rglob("*.json")):
            if not ev_file.is_file():
                continue
            info["evidenceTotal"] += 1
            try:
                parsed = json.loads(ev_file.read_text(encoding="utf-8"))
                valid, _ = verify_evidence_record(parsed)
                if valid:
                    info["evidenceValid"] += 1
                else:
                    info["evidenceTampered"] += 1
            except (OSError, json.JSONDecodeError):
                info["evidenceTampered"] += 1

    gate_eval = evaluate_gate(str(workspace), adapter="cli")
    info["gatePassed"] = gate_eval["passed"]
    info["gateReasons"] = gate_eval["reasons"]
    info["gateWarnings"] = gate_eval["warnings"]
    return info


def run_doctor(
    workspace_path: Optional[str | Path] = None,
    *,
    home_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Strictly READ-ONLY host and workspace diagnostics audit."""
    home = Path(os.path.expanduser(str(home_path))).resolve() if home_path else Path.home().resolve()
    workspace = (
        Path(os.path.expanduser(str(workspace_path))).resolve()
        if workspace_path
        else Path.cwd().resolve()
    )

    binaries = {
        name: _probe_binary_version(_find_binary(name, home))
        for name in ("git", "codex", "claude", "agy", "pi")
    }

    canonical_source = home / ".agents" / "AGENTS.md"
    targets = {
        "canonical": _inspect_rule_file(canonical_source),
        "claude": _inspect_rule_file(home / ".claude" / "CLAUDE.md"),
        "codex": _inspect_rule_file(home / ".codex" / "AGENTS.md"),
        "gemini": _inspect_rule_file(home / ".gemini" / "GEMINI.md"),
        "pi": _inspect_rule_file(home / ".pi" / "agent" / "AGENTS.md"),
    }

    cli_targets = [targets[k] for k in ("claude", "codex", "gemini", "pi")]
    existing_resolved = {t["resolvedPath"] for t in cli_targets if t["resolvedPath"]}
    existing_hashes = {t["sha256"] for t in cli_targets if t["sha256"]}
    missing_clis = [k for k in ("claude", "codex", "gemini", "pi") if not targets[k]["exists"]]
    unlinked_regular = [
        k for k in ("claude", "codex", "gemini", "pi") if targets[k]["exists"] and not targets[k]["isSymlink"]
    ]
    converged = (
        not missing_clis
        and len(existing_resolved) == 1
        and all(targets[k]["isSymlink"] for k in ("claude", "codex", "gemini", "pi"))
    )

    global_rules = {
        "canonicalSource": str(canonical_source),
        "converged": converged,
        "missingCliRules": missing_clis,
        "unlinkedRegularFiles": unlinked_regular,
        "contentDiverged": len(existing_hashes) > 1,
        "distinctResolvedTargets": len(existing_resolved),
        "files": targets,
    }

    codex_cfg = _parse_codex_config(home / ".codex" / "config.toml", home)
    pi_trust = _parse_pi_trust(home / ".pi" / "agent" / "trust.json", workspace)
    git_info = inspect_git_repo(workspace)
    claude_shadow = _audit_claude_shadowing(workspace, home, git_info["toplevel"])
    budgets = _audit_agents_md_budgets(workspace, git_info["toplevel"], codex_cfg["projectDocMaxBytes"])
    hooks = _audit_workspace_hooks(workspace, git_info["isGitRepo"], git_info["gitDir"])
    artifacts = _audit_workspace_artifacts(workspace)

    issues: List[Dict[str, str]] = []
    if not binaries["claude"]["installed"]:
        issues.append({"severity": "info", "area": "binaries", "message": "Claude Code CLI (`claude`) is not installed on PATH."})
    if missing_clis:
        issues.append(
            {
                "severity": "warn",
                "area": "global_rules",
                "message": f"Missing global rules for: {', '.join(missing_clis)}.",
            }
        )
    if len(unlinked_regular) >= 2:
        issues.append(
            {
                "severity": "warn",
                "area": "global_rules",
                "message": f"Unlinked regular global rule files ({', '.join(unlinked_regular)}): drift risk. Run `sync-global`.",
            }
        )
    if global_rules["contentDiverged"]:
        issues.append(
            {
                "severity": "error",
                "area": "global_rules",
                "message": "Global rule files have diverged contents across CLIs.",
            }
        )
    if codex_cfg["staleSkillPaths"]:
        issues.append(
            {
                "severity": "warn",
                "area": "codex",
                "message": f"Codex config.toml has {len(codex_cfg['staleSkillPaths'])} stale [[skills.config]] path(s).",
            }
        )
    if not pi_trust["workspaceTrusted"]:
        issues.append(
            {
                "severity": "warn",
                "area": "pi",
                "message": "Workspace is not covered by ~/.pi/agent/trust.json; `.pi/extensions/` will not execute.",
            }
        )
    if claude_shadow["shadowingRisk"]:
        issues.append(
            {
                "severity": "warn",
                "area": "claude",
                "message": "CLAUDE.md or CLAUDE.local.md without `@AGENTS.md` silently suppresses AGENTS.md in Claude Code v2.1.277+.",
            }
        )
    if budgets["exceedsAntigravityCap"]:
        issues.append(
            {
                "severity": "error",
                "area": "agents_md_budget",
                "message": f"An AGENTS.md file exceeds Antigravity's {ANTIGRAVITY_RULE_MAX_BYTES} B per-file cap.",
            }
        )
    if budgets["exceedsCodexChainCap"]:
        issues.append(
            {
                "severity": "error",
                "area": "agents_md_budget",
                "message": f"Combined AGENTS.md chain ({budgets['chainBytes']} B) exceeds Codex cap ({codex_cfg['projectDocMaxBytes']} B).",
            }
        )
    if artifacts["initialized"]:
        if not artifacts["standaloneGatePresent"]:
            issues.append(
                {
                    "severity": "error",
                    "area": "workspace_artifacts",
                    "message": "Standalone `.agent-artifacts/bin/gate.py` is missing.",
                }
            )
        if artifacts["malformedHandoffLines"] > 0:
            issues.append(
                {
                    "severity": "error",
                    "area": "workspace_artifacts",
                    "message": f"handoffs.jsonl has {artifacts['malformedHandoffLines']} malformed line(s).",
                }
            )
        if artifacts["secretHandoffLines"] > 0:
            issues.append(
                {
                    "severity": "error",
                    "area": "workspace_artifacts",
                    "message": f"handoffs.jsonl has {artifacts['secretHandoffLines']} line(s) containing unredacted secrets.",
                }
            )
        if artifacts["evidenceTampered"] > 0:
            issues.append(
                {
                    "severity": "error",
                    "area": "workspace_artifacts",
                    "message": f"{artifacts['evidenceTampered']} evidence file(s) failed producer/outputSha256 integrity verification.",
                }
            )
    if hooks["pi"]["usesDeprecatedAgentEnd"]:
        issues.append(
            {
                "severity": "error",
                "area": "hooks",
                "message": ".pi/extensions/artifact-gate.ts hooks `agent_end`; must use `agent_before_settle`.",
            }
        )

    return {
        "readOnly": True,
        "home": str(home),
        "workspace": str(workspace),
        "isGitRepo": git_info["isGitRepo"],
        "binaries": binaries,
        "globalRules": global_rules,
        "codex": codex_cfg,
        "piTrust": pi_trust,
        "claudeShadowing": claude_shadow,
        "agentsMdBudgets": budgets,
        "workspaceArtifacts": artifacts,
        "workspaceHooks": hooks,
        "issues": issues,
        "healthy": not any(item["severity"] == "error" for item in issues),
    }


def _backup_into_dir(src: Path, backup_dir: Path, label: str, *, apply: bool) -> str:
    dst = backup_dir / label
    if apply:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink() and not src.exists():
            dst.write_text(f"broken-symlink -> {os.readlink(str(src))}\n", encoding="utf-8")
        else:
            shutil.copy2(str(src), str(dst), follow_symlinks=True)
    return str(dst)


def run_sync_global(
    *,
    home_path: Optional[str | Path] = None,
    source_path: Optional[str | Path] = None,
    skill_source_path: Optional[str | Path] = None,
    trust_pi_dirs: Optional[Sequence[str]] = None,
    prune_codex_stale_skills: bool = False,
    backup_dir_path: Optional[str | Path] = None,
    apply: bool = False,
) -> Dict[str, Any]:
    """Converge global rules, optional skill, Codex stale skills, and Pi trust.

    Strictly defaults to dry-run (`apply=False`): ZERO files are touched unless `apply=True`.
    """
    home = Path(os.path.expanduser(str(home_path))).resolve() if home_path else Path.home().resolve()
    source = (
        Path(os.path.expanduser(str(source_path))).resolve()
        if source_path
        else (home / ".agents" / "AGENTS.md")
    )
    timestamp = utc_now_compact()
    backup_dir = (
        Path(os.path.expanduser(str(backup_dir_path))).resolve()
        if backup_dir_path
        else (home / ".agents" / "backups" / f"sync-global-{timestamp}")
    )

    actions: List[Dict[str, Any]] = []
    backups: List[str] = []
    warnings: List[str] = []
    errors: List[str] = []

    cli_targets: List[Tuple[str, Path]] = [
        ("claude", home / ".claude" / "CLAUDE.md"),
        ("codex", home / ".codex" / "AGENTS.md"),
        ("gemini", home / ".gemini" / "GEMINI.md"),
        ("pi", home / ".pi" / "agent" / "AGENTS.md"),
    ]

    # 1. Seed canonical source if absent
    seed_content: Optional[str] = None
    if not source.exists():
        existing_contents: Dict[str, Tuple[str, Path, List[str]]] = {}
        for cli_name, tgt in cli_targets:
            if tgt.is_file():
                try:
                    raw_bytes = tgt.read_bytes()
                    digest = _sha256_bytes(raw_bytes)
                    text_val = raw_bytes.decode("utf-8", errors="replace")
                    if digest in existing_contents:
                        existing_contents[digest][2].append(cli_name)
                    else:
                        existing_contents[digest] = (text_val, tgt, [cli_name])
                except OSError:
                    continue
        if len(existing_contents) > 1:
            # Check if one unique file is a verbatim strict superset of all smaller copies (zero content loss).
            ranked = sorted(existing_contents.values(), key=lambda item: len(item[0]), reverse=True)
            largest_text, largest_path, largest_clis = ranked[0]
            all_subsets = all(
                (not other_text.strip()) or (other_text.strip() in largest_text)
                for other_text, _, _ in ranked[1:]
            )
            if all_subsets and len(largest_text) > len(ranked[1][0]):
                seed_content = largest_text
                subset_desc = ", ".join(
                    f"{'/'.join(clis)} ({len(txt.encode('utf-8'))} B)"
                    for txt, _, clis in ranked[1:]
                )
                warnings.append(
                    f"Existing global rule file(s) [{subset_desc}] are verbatim subsets of "
                    f"{'/'.join(largest_clis)} ({len(largest_text.encode('utf-8'))} B); "
                    f"seeding {source} from the superset (all originals will be backed up)."
                )
                actions.append(
                    {
                        "action": "seed_canonical_source_from_superset",
                        "source": str(largest_path),
                        "target": str(source),
                    }
                )
            else:
                details = ", ".join(
                    f"{'/'.join(clis)} ({len(txt.encode('utf-8'))} B)"
                    for txt, _, clis in ranked
                )
                errors.append(
                    f"Cannot auto-seed {source}: existing global rule files have conflicting contents "
                    f"[{details}]. Reconcile them manually into {source} first."
                )
        elif len(existing_contents) == 1:
            seed_text, donor_path, _ = next(iter(existing_contents.values()))
            seed_content = seed_text
            actions.append(
                {
                    "action": "seed_canonical_source",
                    "source": str(donor_path),
                    "target": str(source),
                }
            )
        else:
            seed_content = _DEFAULT_GLOBAL_RULES_STUB
            actions.append(
                {
                    "action": "create_default_canonical_source",
                    "target": str(source),
                }
            )

    if errors:
        return {
            "mode": "apply" if apply else "dry-run",
            "applied": False,
            "home": str(home),
            "source": str(source),
            "backupDir": str(backup_dir),
            "actions": actions,
            "backups": backups,
            "warnings": warnings,
            "errors": errors,
        }

    if apply and seed_content is not None:
        atomic_write_text(source, seed_content)

    # 2. Plan & symlink 4 CLI global rule files -> canonical source
    source_real = os.path.realpath(str(source))
    for cli_name, tgt in cli_targets:
        already_linked = False
        if tgt.is_symlink() and tgt.exists():
            if os.path.realpath(str(tgt)) == source_real:
                already_linked = True
        if already_linked:
            actions.append({"action": "noop_already_symlinked", "cli": cli_name, "target": str(tgt)})
            continue

        rel_link = os.path.relpath(str(source), str(tgt.parent))
        backup_label = f"{cli_name}-{tgt.name}"
        needs_backup = tgt.exists() or tgt.is_symlink()
        backup_dst = _backup_into_dir(tgt, backup_dir, backup_label, apply=apply) if needs_backup else None
        if backup_dst:
            backups.append(backup_dst)
        actions.append(
            {
                "action": "symlink_global_rule",
                "cli": cli_name,
                "target": str(tgt),
                "linkTo": rel_link,
                "backup": backup_dst,
            }
        )
        if apply:
            tgt.parent.mkdir(parents=True, exist_ok=True)
            if tgt.exists() or tgt.is_symlink():
                tgt.unlink()
            os.symlink(rel_link, str(tgt))

    # 3. Optional cross-agent skill installation
    default_skill_src = Path(__file__).resolve().parent / "skill" / "SKILL.md"
    resolved_skill_src: Optional[Path] = None
    if skill_source_path:
        resolved_skill_src = Path(os.path.expanduser(str(skill_source_path))).resolve()
        if not resolved_skill_src.is_file():
            errors.append(f"Specified --skill-source does not exist: {resolved_skill_src}")
    elif default_skill_src.is_file():
        resolved_skill_src = default_skill_src

    if resolved_skill_src is not None and not errors:
        skill_dst = home / ".agents" / "skills" / "unified-artifacts" / "SKILL.md"
        src_text = resolved_skill_src.read_text(encoding="utf-8")
        if skill_dst.is_file() and skill_dst.read_text(encoding="utf-8", errors="replace") == src_text:
            actions.append({"action": "noop_skill_up_to_date", "target": str(skill_dst)})
        else:
            bak = (
                _backup_into_dir(skill_dst, backup_dir, "unified-artifacts-SKILL.md", apply=apply)
                if (skill_dst.exists() or skill_dst.is_symlink())
                else None
            )
            if bak:
                backups.append(bak)
            actions.append(
                {
                    "action": "install_skill",
                    "source": str(resolved_skill_src),
                    "target": str(skill_dst),
                    "backup": bak,
                }
            )
            if apply:
                if skill_dst.is_symlink():
                    skill_dst.unlink()
                atomic_write_text(skill_dst, src_text)
    elif not skill_source_path:
        warnings.append(f"Default skill source not found ({default_skill_src}); skipped skill install.")

    # 4. Optional Codex stale [[skills.config]] pruning
    if prune_codex_stale_skills:
        codex_cfg_path = home / ".codex" / "config.toml"
        if not codex_cfg_path.is_file():
            warnings.append(f"Codex config.toml not found at {codex_cfg_path}; nothing to prune.")
        else:
            raw_text = codex_cfg_path.read_text(encoding="utf-8")
            lines = raw_text.splitlines(keepends=True)
            plain_lines = [ln.rstrip("\r\n") for ln in lines]
            blocks = _locate_codex_skill_blocks(plain_lines)
            stale_spans: List[Tuple[int, int, str]] = []
            for blk in blocks:
                raw_p = blk.get("path", "")
                if not raw_p:
                    continue
                exp = str(home / raw_p[2:]) if raw_p.startswith("~/") else raw_p
                p = Path(exp)
                if not p.is_absolute():
                    p = codex_cfg_path.parent / p
                if not p.exists():
                    stale_spans.append((blk["start"], blk["end"], raw_p))
            if stale_spans:
                bak = _backup_into_dir(codex_cfg_path, backup_dir, "codex-config.toml", apply=apply)
                backups.append(bak)
                actions.append(
                    {
                        "action": "prune_codex_stale_skills",
                        "target": str(codex_cfg_path),
                        "removedPaths": [s[2] for s in stale_spans],
                        "backup": bak,
                    }
                )
                if apply:
                    drop_indices = set()
                    for start_i, end_i, _ in stale_spans:
                        for idx in range(start_i, end_i):
                            drop_indices.add(idx)
                    new_text = "".join(ln for idx, ln in enumerate(lines) if idx not in drop_indices)
                    atomic_write_text(codex_cfg_path, new_text)
            else:
                actions.append({"action": "noop_no_stale_codex_skills", "target": str(codex_cfg_path)})

    # 5. Optional Pi trust.json directory additions
    if trust_pi_dirs:
        trust_path = home / ".pi" / "agent" / "trust.json"
        existing_trust: Dict[str, Any] = {}
        if trust_path.is_file():
            try:
                loaded = json.loads(trust_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing_trust = dict(loaded)
                else:
                    errors.append(f"Unexpected non-object format in {trust_path}")
            except json.JSONDecodeError as exc:
                errors.append(f"Invalid JSON in {trust_path}: {exc}")

        if not errors:
            to_add: List[str] = []
            for raw_dir in trust_pi_dirs:
                resolved_dir = os.path.realpath(os.path.expanduser(raw_dir))
                if existing_trust.get(resolved_dir) is not True:
                    to_add.append(resolved_dir)
                    existing_trust[resolved_dir] = True
            if to_add:
                bak = (
                    _backup_into_dir(trust_path, backup_dir, "pi-trust.json", apply=apply)
                    if trust_path.is_file()
                    else None
                )
                if bak:
                    backups.append(bak)
                actions.append(
                    {
                        "action": "update_pi_trust",
                        "target": str(trust_path),
                        "addedDirs": to_add,
                        "backup": bak,
                    }
                )
                if apply:
                    atomic_write_text(trust_path, format_json(existing_trust))
            else:
                actions.append({"action": "noop_pi_trust_up_to_date", "target": str(trust_path)})

    return {
        "mode": "apply" if apply else "dry-run",
        "applied": bool(apply and not errors),
        "home": str(home),
        "source": str(source),
        "backupDir": str(backup_dir),
        "actions": actions,
        "backups": backups,
        "warnings": warnings,
        "errors": errors,
    }
