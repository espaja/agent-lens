"""Universal read-only configuration health diagnostics for Agent Lens."""

from __future__ import annotations

import argparse
import fnmatch
import ipaddress
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import subprocess
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .config_scanner import _is_archived_path, iter_skills_from_manifest, scan_workspaces
from .schema import AuditFinding, WorkspaceNode, display_path, expand_home_path, safe_load_json, slugify_id, uri_to_path
from .settings import SUBDIR_SKIP_NAMES as _SUBDIR_SKIP_NAMES, LensSettings, load_settings

_LOG = logging.getLogger(__name__)
_GRANT_PATH_CALL_RE = re.compile(r"^(?:read_file|write_file|edit_file|delete_file)\((/[^)]+)\)$")
_GRANT_CMD_RE = re.compile(r"^command\((.+)\)$")
_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".py", ".sh")
_LEGACY_RETIRED_CONFIG_TARGETS: Tuple[Tuple[str, str], ...] = (
    (".config/work-env", "Superseded by ~/.config/adk/"),
    (".config/agent-dev-kit", "Superseded by ~/.config/adk/"),
    (".config/agent-skills", "Superseded by ~/.agents/skills/ and ~/.gemini/config/skills.json"),
    (".config/adk/ci.token", "Plaintext token file is retired; use external credential store or env refs"),
)
_SSH_HOST_LINE_RE = re.compile(r"^host(?:\s+|=)(.+)$", re.IGNORECASE)
_SEMVER_RE = re.compile(r"\b(\d+)\.(\d+)\.(\d+)\b")
_ADK_DOC_VER_BEFORE_RE = re.compile(r"(?i)(?:adk|agent-dev-kit)[^\n]{0,40}?\bv?(\d+\.\d+\.\d+)\b")
_ADK_DOC_VER_AFTER_RE = re.compile(r"(?i)\bv?(\d+\.\d+\.\d+)\b[^\n]{0,20}?(?:adk|agent-dev-kit)")


def _build_local_path_regex(prefixes: Sequence[str]) -> Optional[re.Pattern[str]]:
    cleaned = [re.escape(p if p.endswith("/") else p + "/") for raw in prefixes if (p := str(raw or "").strip()).startswith("/")]
    return re.compile(r"((?:" + "|".join(cleaned) + r")[^\s\"')]+)") if cleaned else None


def _is_bridged_dir(claude_sk: pathlib.Path, agents_sk: pathlib.Path) -> bool:
    try:
        return claude_sk.is_symlink() and os.path.realpath(str(claude_sk)) == os.path.realpath(str(agents_sk))
    except OSError:
        return False


def _iter_workspace_subdirs(ws_path: pathlib.Path, max_depth: int = 2, skip_names: Optional[Iterable[str]] = None) -> List[pathlib.Path]:
    found: List[pathlib.Path] = []
    skip_set = frozenset(skip_names) if skip_names is not None else _SUBDIR_SKIP_NAMES
    try:
        if not ws_path.is_dir():
            return found
    except OSError:
        return found

    def _walk(cur: pathlib.Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            children = sorted(cur.iterdir(), key=lambda x: x.name)
        except OSError:
            return
        for ch in children:
            if ch.name.startswith(".") or ch.name in skip_set or ch.name.lower() in skip_set:
                continue
            try:
                if not ch.is_dir() or ch.is_symlink():
                    continue
            except OSError:
                continue
            if (ch / ".agents" / "skills").is_dir() or (ch / ".agents" / "skills.json").is_file() or (ch / ".claude" / "skills").is_dir():
                found.append(ch)
            if depth < max_depth:
                _walk(ch, depth + 1)

    _walk(ws_path, 1)
    return found


def _finding(
    fid: str, category: str, title: str, detail: str, path: str, suggested: str, *,
    fixable: bool = False, fix_action: str = "", fix_label: str = "", fix_payload: Optional[Dict[str, Any]] = None,
) -> AuditFinding:
    return {
        "id": fid, "severity": "warn", "category": category, "title": title, "detail": detail,
        "path": path, "suggestedAction": suggested, "fixable": fixable,
        "fixAction": fix_action, "fixLabel": fix_label, "fixPayload": fix_payload or {},
    }


def _check_dangling_symlinks(home_dir: pathlib.Path, gemini_dir: pathlib.Path, global_agents_dir: pathlib.Path, workspaces: Sequence[WorkspaceNode], settings: Optional[LensSettings] = None) -> List[AuditFinding]:
    cfg = settings or load_settings(home_dir=home_dir)
    skip_names = cfg.get_subdir_skip_names()
    findings: List[AuditFinding] = []
    checked: Set[str] = set()

    def _inspect_link(p: pathlib.Path) -> None:
        if str(p) in checked:
            return
        checked.add(str(p))
        try:
            if not p.is_symlink() or p.exists():
                return
            target = os.readlink(str(p))
        except OSError:
            return
        findings.append(_finding(
            f"audit-dangling-{slugify_id(display_path(p, home_dir))}", "dangling_symlink",
            f"Broken symlink: {p.name}", f"Symlink {display_path(p, home_dir)} points to missing target: {target}",
            str(p), "Remove the broken symlink or point it to a valid path",
            fixable=True, fix_action="remove_dangling_symlink", fix_label="Remove broken symlink", fix_payload={"path": str(p)},
        ))

    def _inspect_dir(d: pathlib.Path) -> None:
        try:
            if d.is_dir():
                for e in sorted(d.iterdir(), key=lambda x: x.name):
                    _inspect_link(e)
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    def _inspect_claude(c_sk: pathlib.Path, a_sk: pathlib.Path) -> None:
        try:
            if c_sk.is_symlink():
                if not c_sk.exists():
                    _inspect_link(c_sk)
                elif not _is_bridged_dir(c_sk, a_sk):
                    _inspect_dir(c_sk)
                return
        except OSError:
            return
        _inspect_dir(c_sk)

    for cand in cfg.get_dotfile_links(home_dir=home_dir, gemini_dir=gemini_dir):
        _inspect_link(cand)
    g_sk = global_agents_dir / "skills"
    _inspect_dir(g_sk)
    _inspect_dir(home_dir / ".codex" / "skills")
    _inspect_claude(home_dir / ".claude" / "skills", g_sk)
    _inspect_dir(gemini_dir / "config")

    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        _inspect_link(wp / "AGENTS.md")
        _inspect_link(wp / "GEMINI.md")
        _inspect_dir(wp / ".agents" / "skills")
        _inspect_dir(wp / ".agents" / "rules")
        _inspect_claude(wp / ".claude" / "skills", wp / ".agents" / "skills")
        for sub_p in _iter_workspace_subdirs(wp, max_depth=cfg.subdir_max_depth, skip_names=skip_names):
            _inspect_dir(sub_p / ".agents" / "skills")
            _inspect_claude(sub_p / ".claude" / "skills", sub_p / ".agents" / "skills")
    return findings


def _check_stale_projects(home_dir: pathlib.Path, gemini_dir: pathlib.Path) -> List[AuditFinding]:
    findings: List[AuditFinding] = []
    pdir = gemini_dir / "config" / "projects"
    try:
        pfiles = sorted(pdir.glob("*.json"), key=lambda x: x.name) if pdir.is_dir() else []
    except OSError:
        return findings
    for pf in pfiles:
        data = safe_load_json(pf)
        resources = (data.get("projectResources") or {}).get("resources") if isinstance(data, dict) and isinstance(data.get("projectResources"), dict) else None
        if not isinstance(resources, list):
            continue
        proj_name = str(data.get("name") or pf.stem)  # type: ignore[union-attr]
        for res in resources:
            if not isinstance(res, dict):
                continue
            uri = res.get("folderUri") or (res["gitFolder"].get("folderUri") if isinstance(res.get("gitFolder"), dict) else None)
            target = uri_to_path(uri) if isinstance(uri, str) else None
            if target is None:
                continue
            try:
                exists = target.exists()
            except OSError:
                exists = False
            if not exists:
                findings.append(_finding(
                    f"audit-stale-project-{slugify_id(pf.stem)}", "stale_project", f"Stale project entry: {proj_name}",
                    f"{display_path(pf, home_dir)} points to a missing directory: {display_path(target, home_dir)}",
                    str(pf), "Back up and remove this stale project metadata JSON",
                    fixable=True, fix_action="remove_stale_project", fix_label="Back up & remove", fix_payload={"path": str(pf)},
                ))
    return findings


def _is_stale_permission_entry(grant: str, home_dir: pathlib.Path, settings: Optional[LensSettings] = None) -> Optional[str]:
    cfg = settings or load_settings(home_dir=home_dir)
    if not (g := grant.strip()):
        return None
    if "/brain/" in g and "/scratch/" in g:
        return "References a one-off session scratch directory (brain/*/scratch/)"

    def _check_p(p: pathlib.Path, missing_prefix: str) -> Optional[str]:
        if _is_archived_path(p, cfg.archived_dir_names):
            return f"References archived directory path: {display_path(p, home_dir)}"
        try:
            if not p.exists():
                return f"{missing_prefix}: {display_path(p, home_dir)}"
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        return None

    if (mf := _GRANT_PATH_CALL_RE.match(g)):
        return _check_p(pathlib.Path(mf.group(1)), "Granted path no longer exists")
    if (mc := _GRANT_CMD_RE.match(g)):
        cmd_body = mc.group(1).strip()
        if cmd_body.startswith("ssh ") or " ssh " in cmd_body:
            return None
        try:
            tokens = shlex.split(cmd_body)
        except ValueError:
            tokens = cmd_body.split()
        if tokens and tokens[0].startswith("/") and (r := _check_p(pathlib.Path(tokens[0]), "Command executable no longer exists")):
            return r
        if (lp_re := _build_local_path_regex(cfg.local_path_prefixes)) is not None:
            for mp in lp_re.finditer(cmd_body):
                if (r := _check_p(pathlib.Path(mp.group(1).rstrip(",;")), "Local path referenced by command no longer exists")):
                    return r
    return None


def _locate_allowlist_entry_lines(raw_text: str, entries: Sequence[Any]) -> Dict[int, int]:
    lines = raw_text.splitlines() if raw_text else []
    if not lines:
        return {}
    start_idx = next((i for i, ln in enumerate(lines) if '"globalPermissionGrants"' in ln), 0)
    start_idx = next((i for i in range(start_idx, len(lines)) if '"allow"' in lines[i]), start_idx)
    line_map, cursor = {}, start_idx
    for idx, entry in enumerate(entries):
        if not isinstance(entry, str):
            continue
        enc_u, enc_a = json.dumps(entry, ensure_ascii=False), json.dumps(entry, ensure_ascii=True)
        for scan_start in (cursor, start_idx, 0):
            hit = next((i for i in range(scan_start, len(lines)) if enc_u in lines[i] or (enc_a != enc_u and enc_a in lines[i])), None)
            if hit is not None:
                line_map[idx], cursor = hit + 1, hit + 1
                break
    return line_map


def _check_stale_permissions(home_dir: pathlib.Path, gemini_dir: pathlib.Path, settings: Optional[LensSettings] = None) -> List[AuditFinding]:
    cfg = settings or load_settings(home_dir=home_dir)
    config_json = gemini_dir / "config" / "config.json"
    cfg_data = safe_load_json(config_json)
    allow = ((cfg_data or {}).get("userSettings") or {}).get("globalPermissionGrants", {}).get("allow") if isinstance(cfg_data, dict) and isinstance(cfg_data.get("userSettings"), dict) and isinstance(cfg_data["userSettings"].get("globalPermissionGrants"), dict) else None
    if not isinstance(allow, list):
        return []
    try:
        raw_text = config_json.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raw_text = ""
    entry_lines = _locate_allowlist_entry_lines(raw_text, allow)
    findings: List[AuditFinding] = []
    for idx, entry in enumerate(allow):
        if not isinstance(entry, str) or not (reason := _is_stale_permission_entry(entry, home_dir, settings=cfg)):
            continue
        fp: Dict[str, Any] = {"path": str(config_json), "grantEntry": entry}
        f = _finding(
            f"audit-stale-perm-{idx}", "stale_permission", f"Stale global allowlist grant (#{idx + 1})",
            f"{reason}. Entry: {entry if len(entry) <= 72 else entry[:69] + '...'}", str(config_json),
            "Back up config.json and remove this stale allowlist grant",
            fixable=True, fix_action="remove_stale_permission", fix_label="Remove grant", fix_payload=fp,
        )
        if (ln := entry_lines.get(idx)) is not None:
            f["line"] = fp["line"] = ln
        findings.append(f)
    return findings


def _check_broken_mcp_servers(home_dir: pathlib.Path, gemini_dir: pathlib.Path) -> List[AuditFinding]:
    findings: List[AuditFinding] = []
    seen: Set[Tuple[str, str]] = set()
    for mcp_path in (gemini_dir / "config" / "mcp_config.json", gemini_dir / "antigravity" / "mcp_config.json"):
        servers = (safe_load_json(mcp_path) or {}).get("mcpServers")
        if not isinstance(servers, dict):
            continue
        for srv_name in sorted(servers):
            srv_cfg = servers[srv_name]
            if not isinstance(srv_cfg, dict) or (str(mcp_path), srv_name) in seen:
                continue
            seen.add((str(mcp_path), srv_name))
            reasons: List[str] = []
            if (cmd := str(srv_cfg.get("command") or "").strip()).startswith("/"):
                try:
                    if not pathlib.Path(cmd).exists():
                        reasons.append(f"Launch command not found: {display_path(pathlib.Path(cmd), home_dir)}")
                except OSError as exc:
                    _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
            for arg in (srv_cfg.get("args") if isinstance(srv_cfg.get("args"), list) else ()):
                if isinstance(arg, str) and (a := arg.strip()).startswith("/") and a.lower().endswith(_SCRIPT_SUFFIXES):
                    try:
                        if not pathlib.Path(a).exists():
                            reasons.append(f"Entry script not found: {display_path(pathlib.Path(a), home_dir)}")
                    except OSError as exc:
                        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
            if reasons:
                findings.append(_finding(
                    f"audit-broken-mcp-{slugify_id(srv_name)}", "broken_mcp", f"Broken MCP server: {srv_name}",
                    f"Invalid MCP configuration in {display_path(mcp_path, home_dir)}: {'; '.join(reasons)}",
                    str(mcp_path), "Update mcp_config.json with a valid executable path or reinstall the tool",
                ))
    return findings


def _is_clean_managed_copy(entry: pathlib.Path, global_real: str) -> bool:
    meta = safe_load_json(entry / ".agent-lens-managed.json")
    raw_src = (meta.get("canonicalPath") or meta.get("sourcePath")) if meta else None
    if not isinstance(raw_src, str) or not raw_src.strip():
        return False
    try:
        src_real = os.path.realpath(raw_src.strip())
        eff_global = global_real
        if (g_meta := safe_load_json(pathlib.Path(global_real) / ".agent-lens-managed.json")):
            g_src = g_meta.get("canonicalPath") or g_meta.get("sourcePath")
            if isinstance(g_src, str) and g_src.strip():
                eff_global = os.path.realpath(g_src.strip())
        if src_real not in (global_real, eff_global):
            return False
        ws_sk, g_sk = entry / "SKILL.md", pathlib.Path(global_real) / "SKILL.md"
        return ws_sk.is_file() and g_sk.is_file() and ws_sk.read_bytes() == g_sk.read_bytes()
    except OSError:
        return False


def _check_skill_shadow_conflicts(home_dir: pathlib.Path, global_agents_dir: pathlib.Path, workspaces: Sequence[WorkspaceNode], gemini_dir: Optional[pathlib.Path] = None) -> List[AuditFinding]:
    global_map: Dict[str, Tuple[pathlib.Path, str]] = {}
    g_dir = global_agents_dir / "skills"
    try:
        if g_dir.is_dir():
            for e in sorted(g_dir.iterdir(), key=lambda x: x.name):
                if not e.name.startswith("."):
                    try:
                        if (e.resolve() / "SKILL.md").is_file():
                            global_map[e.name] = (e, os.path.realpath(str(e)))
                    except OSError:
                        continue
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    if gemini_dir is not None:
        for slug, sk_dir, _ in iter_skills_from_manifest(gemini_dir / "config" / "skills.json", gemini_dir / "config", home_dir, skip_symlinks=True):
            if slug not in global_map:
                try:
                    if (sk_dir / "SKILL.md").is_file():
                        global_map[slug] = (sk_dir, os.path.realpath(str(sk_dir)))
                except OSError:
                    continue
    if not global_map:
        return []
    findings: List[AuditFinding] = []
    for ws in workspaces:
        ws_sk_dir = pathlib.Path(ws["fullPath"]) / ".agents" / "skills"
        try:
            entries = sorted(ws_sk_dir.iterdir(), key=lambda x: x.name) if ws_sk_dir.is_dir() else []
        except OSError:
            continue
        for e in entries:
            if e.name.startswith(".") or e.name not in global_map:
                continue
            try:
                if not (e.resolve() / "SKILL.md").is_file():
                    continue
                ws_real = os.path.realpath(str(e))
            except OSError:
                continue
            g_entry, g_real = global_map[e.name]
            if ws_real != g_real and not _is_clean_managed_copy(e, g_real):
                findings.append(_finding(
                    f"audit-shadow-{slugify_id(ws['id'] + '-' + e.name)}", "skill_shadow_conflict",
                    f"Shadowed skill: {e.name} ({ws['label']})",
                    f"Global {display_path(g_entry, home_dir)} (target {display_path(pathlib.Path(g_real), home_dir)}) and workspace {display_path(e, home_dir)} (target {display_path(pathlib.Path(ws_real), home_dir)}) point to different copies; workspace may shadow global.",
                    str(e / "SKILL.md"), "Review and unify mount sources in Manage -> Skills",
                ))
    return findings


def _check_manifest_path_errors(home_dir: pathlib.Path, gemini_dir: pathlib.Path, workspaces: Sequence[WorkspaceNode], settings: Optional[LensSettings] = None) -> List[AuditFinding]:
    cfg = settings or load_settings(home_dir=home_dir)
    findings: List[AuditFinding] = []
    g_manifest = gemini_dir / "config" / "skills.json"
    if (g_data := safe_load_json(g_manifest)) and isinstance(g_data.get("entries"), list):
        for idx, entry in enumerate(g_data["entries"]):
            raw_p = (entry.get("path") if isinstance(entry, dict) else (entry if isinstance(entry, str) else "")) or ""
            if isinstance(raw_p, str) and ((raw_p := raw_p.strip()) == "~" or raw_p.startswith("~/")):
                expanded = str(expand_home_path(raw_p, home_dir))
                findings.append(_finding(
                    f"audit-manifest-tilde-{idx}-{slugify_id(raw_p)}", "manifest_path_error",
                    f"Unexpanded ~ path in global skills.json: {raw_p}",
                    f'Antigravity does not expand tilde path "{raw_p}" in {display_path(g_manifest, home_dir)}, causing this entry to fail silently. Use absolute path: {expanded}',
                    str(g_manifest), "Expand to absolute path (with automatic backup)",
                    fixable=True, fix_action="fix_manifest_tilde_path", fix_label="Expand path",
                    fix_payload={"manifestPath": str(g_manifest), "rawPath": raw_p, "expandedPath": expanded},
                ))
    for ws in workspaces:
        ws_p = pathlib.Path(ws["fullPath"])
        ws_real = os.path.realpath(str(ws_p)).rstrip(os.sep)
        cands = [ws_p / ".agents" / "skills.json", *(s / ".agents" / "skills.json" for s in _iter_workspace_subdirs(ws_p, max_depth=cfg.subdir_max_depth, skip_names=cfg.get_subdir_skip_names()))]
        for mp in cands:
            if not (mdata := safe_load_json(mp)) or not isinstance(mdata.get("entries"), list):
                continue
            for idx, entry in enumerate(mdata["entries"]):
                raw_p = entry.get("path") if isinstance(entry, dict) else (entry if isinstance(entry, str) else "")
                if not isinstance(raw_p, str) or not (raw_p := raw_p.strip()):
                    continue
                rp = expand_home_path(raw_p, home_dir)
                rr = os.path.realpath(str(rp if rp.is_absolute() else (mp.parent / rp)))
                if not (rr == ws_real or rr.startswith(ws_real + os.sep)):
                    findings.append(_finding(
                        f"audit-manifest-escape-{slugify_id(ws['id'] + '-' + str(idx))}", "manifest_path_error",
                        f"Invalid workspace skills.json path ({ws['label']})",
                        f"{display_path(mp, home_dir)} points to {raw_p}, which escapes workspace root {ws['label']}. Antigravity rejects workspace manifest paths outside the workspace root; use a managed copy instead.",
                        str(mp), "Remove escaping entry and re-apply mount in Manage -> Skills (creates a managed copy)",
                    ))
    return findings


def _check_symlinked_antigravity_skills(home_dir: pathlib.Path, gemini_dir: pathlib.Path, global_agents_dir: pathlib.Path, workspaces: Sequence[WorkspaceNode], settings: Optional[LensSettings] = None) -> List[AuditFinding]:
    cfg = settings or load_settings(home_dir=home_dir)
    findings: List[AuditFinding] = []
    seen: Set[str] = set()

    def _scan_pair(skills_dir: pathlib.Path, manifest_path: pathlib.Path, is_global: bool) -> None:
        try:
            entries = sorted(skills_dir.iterdir(), key=lambda x: x.name) if skills_dir.is_dir() else []
        except OSError:
            return
        declared: Set[str] = set()
        if is_global:
            for _, sk_dir, _ in iter_skills_from_manifest(manifest_path, manifest_path.parent, home_dir, skip_symlinks=True):
                try:
                    declared.add(os.path.realpath(str(sk_dir)))
                except OSError:
                    continue
        for e in entries:
            if e.name.startswith(".") or str(e) in seen:
                continue
            try:
                if not e.is_symlink() or not e.exists():
                    continue
                canon = pathlib.Path(os.path.realpath(str(e)))
                if not (canon / "SKILL.md").is_file():
                    continue
            except OSError:
                continue
            if is_global and str(canon) in declared:
                continue
            seen.add(str(e))
            detail, fix_lbl, sugg = (
                (f"Antigravity directory scanner skips symlinked directories ({display_path(e, home_dir)}). Declare it in {display_path(manifest_path, home_dir)} via absolute path + include_only.", "Migrate to skills.json", "Declare this skill in global skills.json using absolute path + include_only")
                if is_global else
                (f"Antigravity skips or rejects workspace skill symlinks ({display_path(e, home_dir)}). Convert to a managed copy inside the workspace (synced automatically on update).", "Convert to managed copy", "Replace workspace symlink with an Agent Lens managed copy")
            )
            findings.append(_finding(
                f"audit-symlink-skill-{slugify_id(display_path(e, home_dir))}", "symlink_skill_ignored",
                f"Symlinked skill may be ignored: {e.name}", detail, str(e / "SKILL.md"), sugg,
                fixable=True, fix_action="migrate_skill_symlink_to_manifest", fix_label=fix_lbl,
                fix_payload={"manifestPath": str(manifest_path), "symlinkPath": str(e), "canonicalPath": str(canon), "slug": canon.name, "isGlobal": is_global},
            ))

    _scan_pair(global_agents_dir / "skills", gemini_dir / "config" / "skills.json", is_global=True)
    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        _scan_pair(wp / ".agents" / "skills", wp / ".agents" / "skills.json", is_global=False)
        for sub_p in _iter_workspace_subdirs(wp, max_depth=cfg.subdir_max_depth, skip_names=cfg.get_subdir_skip_names()):
            _scan_pair(sub_p / ".agents" / "skills", sub_p / ".agents" / "skills.json", is_global=False)
    return findings


def _check_legacy_retired_configs(home_dir: pathlib.Path) -> List[AuditFinding]:
    findings: List[AuditFinding] = []
    for rel_posix, reason in _LEGACY_RETIRED_CONFIG_TARGETS:
        target = home_dir / rel_posix
        try:
            present = target.exists() or target.is_symlink()
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
            continue
        if not present:
            continue
        disp = display_path(target, home_dir)
        findings.append(_finding(
            f"audit-legacy-config-{slugify_id(rel_posix)}",
            "legacy_config_drift",
            f"Retired config path still present: {disp}",
            f"{disp} still exists on disk. {reason}.",
            str(target),
            "Archive or remove this retired config path after confirming nothing depends on it",
        ))
    return findings


def _collect_ssh_config_patterns(home_dir: pathlib.Path) -> Optional[Set[str]]:
    ssh_dir = home_dir / ".ssh"
    cfg_files: List[pathlib.Path] = []
    main_cfg = ssh_dir / "config"
    try:
        if main_cfg.is_file():
            cfg_files.append(main_cfg)
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    conf_d = ssh_dir / "config.d"
    try:
        if conf_d.is_dir():
            cfg_files.extend(sorted((p for p in conf_d.glob("*.conf") if p.is_file()), key=lambda x: x.name))
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    if not cfg_files:
        return None
    patterns: Set[str] = set()
    for cf in cfg_files:
        try:
            raw = cf.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
            continue
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m = _SSH_HOST_LINE_RE.match(stripped)
            if not m:
                continue
            for token in m.group(1).split():
                if not token or token.startswith("!") or token == "*":
                    continue
                patterns.add(token)
    return patterns


def _is_raw_ipv4(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False


def _matches_ssh_alias(alias: str, patterns: Set[str]) -> bool:
    return any(fnmatch.fnmatchcase(alias, pat) for pat in patterns)


def _check_adk_ssh_alias_drift(home_dir: pathlib.Path) -> List[AuditFinding]:
    adk_cfg = home_dir / ".config" / "adk" / "config.json"
    cfg_data = safe_load_json(adk_cfg)
    if not isinstance(cfg_data, dict):
        return []
    host_obj = cfg_data.get("host")
    connections = host_obj.get("connections") if isinstance(host_obj, dict) else None
    if not isinstance(connections, dict):
        connections = cfg_data.get("connections") if isinstance(cfg_data.get("connections"), dict) else None
    if not isinstance(connections, dict) or not connections:
        return []

    ssh_patterns = _collect_ssh_config_patterns(home_dir)
    findings: List[AuditFinding] = []
    disp_cfg = display_path(adk_cfg, home_dir)
    for conn_name in sorted(connections):
        conn = connections[conn_name]
        if not isinstance(conn, dict):
            continue
        raw_alias = str(conn.get("ssh_alias") or "").strip()
        if not raw_alias:
            continue
        host_part = raw_alias.rsplit("@", 1)[-1].strip()
        if _is_raw_ipv4(host_part):
            findings.append(_finding(
                f"audit-adk-ssh-raw-ip-{slugify_id(conn_name)}",
                "adk_ssh_alias_drift",
                f"ADK connection uses raw IPv4 address: {conn_name}",
                f"Connection '{conn_name}' in {disp_cfg} sets ssh_alias to a raw IPv4 address instead of a named SSH Host alias.",
                str(adk_cfg),
                "Define a named Host entry in ~/.ssh/config (or ~/.ssh/config.d/*.conf) and reference that alias in ~/.config/adk/config.json",
            ))
            continue
        if ssh_patterns is not None and not (_matches_ssh_alias(host_part, ssh_patterns) or _matches_ssh_alias(raw_alias, ssh_patterns)):
            findings.append(_finding(
                f"audit-adk-ssh-missing-{slugify_id(conn_name)}",
                "adk_ssh_alias_drift",
                f"ADK SSH alias not defined in SSH config: {host_part}",
                f"Connection '{conn_name}' in {disp_cfg} references SSH alias '{host_part}', which is not defined in ~/.ssh/config or ~/.ssh/config.d/*.conf.",
                str(adk_cfg),
                "Add a matching Host stanza to ~/.ssh/config (or ~/.ssh/config.d/*.conf) or update ssh_alias in ~/.config/adk/config.json",
            ))
    return findings


def _parse_semver(raw: str) -> Optional[Tuple[int, int, int]]:
    m = _SEMVER_RE.search(raw)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _detect_installed_adk_version(home_dir: pathlib.Path, override: Optional[str] = None) -> Optional[Tuple[int, int, int]]:
    if override:
        return _parse_semver(override)
    versions: List[Tuple[int, int, int]] = []
    share_dir = home_dir / ".local" / "share" / "adk"
    for scan_dir in (share_dir, share_dir / "releases"):
        try:
            if not scan_dir.is_dir():
                continue
            for entry in scan_dir.iterdir():
                ver = _parse_semver(entry.name)
                if ver is not None:
                    versions.append(ver)
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    if versions:
        return max(versions)
    try:
        is_real_home = home_dir.resolve() == pathlib.Path.home().resolve()
    except OSError:
        is_real_home = False
    if is_real_home and (adk_bin := shutil.which("adk")):
        try:
            proc = subprocess.run([adk_bin, "--version"], capture_output=True, text=True, timeout=2, check=False)
            ver = _parse_semver(proc.stdout or proc.stderr or "")
            if ver is not None:
                return ver
        except (OSError, subprocess.SubprocessError) as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return None


def _extract_adk_doc_versions(text: str) -> List[Tuple[int, int, int]]:
    found: List[Tuple[int, int, int]] = []
    for pat in (_ADK_DOC_VER_BEFORE_RE, _ADK_DOC_VER_AFTER_RE):
        for m in pat.finditer(text):
            ver = _parse_semver(m.group(1))
            if ver is not None:
                found.append(ver)
    return found


def _check_work_repo_adk_drift(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    installed_adk_version: Optional[str] = None,
) -> List[AuditFinding]:
    findings: List[AuditFinding] = []
    installed_ver = _detect_installed_adk_version(home_dir, override=installed_adk_version)
    installed_str = f"{installed_ver[0]}.{installed_ver[1]}.{installed_ver[2]}" if installed_ver else ""
    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        adk_doc = wp / "docs" / "agents" / "adk-integration.md"
        if installed_ver is not None:
            try:
                if adk_doc.is_file():
                    doc_text = adk_doc.read_text(encoding="utf-8", errors="replace")
                    pinned = _extract_adk_doc_versions(doc_text)
                    if pinned:
                        max_pinned = max(pinned)
                        if max_pinned < installed_ver:
                            pinned_str = f"{max_pinned[0]}.{max_pinned[1]}.{max_pinned[2]}"
                            findings.append(_finding(
                                f"audit-work-adk-ver-{slugify_id(ws['id'])}",
                                "work_repo_adk_drift",
                                f"Outdated ADK version in {ws['label']} docs ({pinned_str} < {installed_str})",
                                f"{display_path(adk_doc, home_dir)} pins ADK {pinned_str}, while installed ADK is {installed_str}.",
                                str(adk_doc),
                                "Update docs/agents/adk-integration.md to align with the installed ADK version",
                            ))
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

        claude_md = wp / "CLAUDE.md"
        agents_md = wp / "AGENTS.md"
        try:
            if claude_md.is_file() and not agents_md.exists() and not agents_md.is_symlink():
                claude_text = claude_md.read_text(encoding="utf-8", errors="replace")
                if "ci/build_script/" in claude_text:
                    findings.append(_finding(
                        f"audit-work-missing-agents-{slugify_id(ws['id'])}",
                        "work_repo_adk_drift",
                        f"Missing AGENTS.md entry in {ws['label']}",
                        f"{display_path(claude_md, home_dir)} references ci/build_script/ build scripts, but the workspace has no AGENTS.md entry file.",
                        str(claude_md),
                        "Add a concise AGENTS.md entry file (or bridge to CLAUDE.md) so multi-agent sessions discover project build rules",
                    ))
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return findings


def run_audit(home_dir: Optional[pathlib.Path] = None, code_root: Optional[pathlib.Path] = None, global_agents_dir: Optional[pathlib.Path] = None, gemini_dir: Optional[pathlib.Path] = None, workspaces: Optional[Sequence[WorkspaceNode]] = None, settings: Optional[LensSettings] = None) -> List[AuditFinding]:
    home = (home_dir or pathlib.Path.home()).expanduser()
    cfg = settings or load_settings(home_dir=home, cli_overrides={"code_root": code_root} if code_root is not None else None)
    gagents, gdir = (global_agents_dir or (home / ".agents")).expanduser(), (gemini_dir or (home / ".gemini")).expanduser()
    ws_list = list(workspaces) if workspaces is not None else scan_workspaces(home, cfg.code_root, gdir, settings=cfg)
    return [
        *_check_dangling_symlinks(home, gdir, gagents, ws_list, settings=cfg),
        *_check_stale_projects(home, gdir),
        *_check_stale_permissions(home, gdir, settings=cfg),
        *_check_broken_mcp_servers(home, gdir),
        *_check_skill_shadow_conflicts(home, gagents, ws_list, gemini_dir=gdir),
        *_check_manifest_path_errors(home, gdir, ws_list, settings=cfg),
        *_check_symlinked_antigravity_skills(home, gdir, gagents, ws_list, settings=cfg),
        *_check_legacy_retired_configs(home),
        *_check_adk_ssh_alias_drift(home),
        *_check_work_repo_adk_drift(home, ws_list),
    ]


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Universal read-only Antigravity configuration health auditor.")
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--home", default=str(pathlib.Path.home()))
    ap.add_argument("--code-root", default=None)
    ap.add_argument("--agents-dir", default=None)
    ap.add_argument("--gemini-dir", default=None)
    args = ap.parse_args(argv)
    home = pathlib.Path(args.home).expanduser()
    cfg = load_settings(home_dir=home, cli_overrides={"code_root": args.code_root} if args.code_root else None)
    findings = run_audit(
        home_dir=home, code_root=cfg.code_root,
        global_agents_dir=pathlib.Path(args.agents_dir).expanduser() if args.agents_dir else (home / ".agents"),
        gemini_dir=pathlib.Path(args.gemini_dir).expanduser() if args.gemini_dir else (home / ".gemini"),
        settings=cfg,
    )
    if args.as_json:
        print(json.dumps({"ok": True, "count": len(findings), "findings": findings}, ensure_ascii=False, indent=2))
    else:
        for f in findings:
            print(f"[{f['severity'].upper()}][{f['category']}] {f['title']}: {f['detail']}")
        if not findings:
            print("[OK] No configuration issues detected.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
