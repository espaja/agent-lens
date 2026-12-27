"""Universal read-only configuration health diagnostics for Backread."""

from __future__ import annotations

import argparse
import copy
import fnmatch
import hashlib
import ipaddress
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import threading
from typing import Any, Collection, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .config_scanner import (
    _is_archived_path,
    batch_link_sig_map,
    batch_stat_map,
    batch_stat_sigs,
    batch_stats_match,
    iter_skills_from_manifest,
    iter_workspace_skill_subdirs,
    parse_cache_get_many_compat,
    parse_cache_put_many_compat,
    prune_redundant_missing_watched,
    scan_workspaces,
)
from .schema import AuditFinding, WorkspaceNode, display_path, expand_home_path, safe_load_json, slugify_id, uri_to_path
from .settings import SUBDIR_SKIP_NAMES as _SUBDIR_SKIP_NAMES, LensSettings, load_settings

_LOG = logging.getLogger(__name__)
_ORIG_LOAD_SETTINGS = load_settings
_GRANT_PATH_CALL_RE = re.compile(r"^(?:read_file|write_file|edit_file|delete_file)\((/[^)]+)\)$")
_GRANT_CMD_RE = re.compile(r"^command\((.+)\)$")
_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".py", ".sh")
_SSH_HOST_LINE_RE = re.compile(r"^host(?:\s+|=)(.+)$", re.IGNORECASE)
_SEMVER_RE = re.compile(r"\b(\d+)\.(\d+)\.(\d+)\b")

_AUDIT_CACHE_LOCK = threading.Lock()
_AUDIT_MEM_CACHE: Dict[str, Tuple[Tuple[Tuple[str, int, int, int], ...], Tuple[Tuple[str, int, int, int, int, int], ...], Dict[str, Any]]] = {}
_AUDIT_FULL_FAST_CACHE: Dict[Any, Tuple[Tuple[Tuple[str, int, int, int], ...], Tuple[Tuple[str, int, int, int, int, int], ...], Dict[str, Any]]] = {}
_MAX_AUDIT_MEM_ENTRIES = 256


def invalidate_audit_cache() -> None:
    with _AUDIT_CACHE_LOCK:
        _AUDIT_MEM_CACHE.clear()
        _AUDIT_FULL_FAST_CACHE.clear()


def _link_stat_sig(path_str: str) -> Tuple[str, int, int, int, int, int]:
    res = batch_link_sig_map([path_str]).get(path_str, (0, 0, 0, 0, 0))
    return (path_str, res[0], res[1], res[2], res[3], res[4])


def _batch_link_sigs(paths: Sequence[str], *, home_dir: Optional[pathlib.Path] = None) -> Tuple[Tuple[str, int, int, int, int, int], ...]:
    dedup = list(dict.fromkeys(paths))
    if not dedup:
        return ()
    lmap = batch_link_sig_map(dedup, home_dir=home_dir)
    return tuple((p, *lmap[p]) for p in dedup)


def _links_still_match(expected: Sequence[Tuple[str, int, int, int, int, int]]) -> bool:
    for p, l_mode, l_mt, l_sz, s_mt, s_sz in expected:
        if _link_stat_sig(p) != (p, l_mode, l_mt, l_sz, s_mt, s_sz):
            return False
    return True


def _deserialize_stats(raw: Any) -> Optional[Tuple[Tuple[str, int, int, int], ...]]:
    if not isinstance(raw, list):
        return None
    out: List[Tuple[str, int, int, int]] = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) != 4 or not isinstance(row[0], str):
            return None
        out.append((row[0], int(row[1]), int(row[2]), int(row[3])))
    return tuple(out)


def _clone_audit_buckets(buckets: Dict[str, List[AuditFinding]]) -> Dict[str, List[AuditFinding]]:
    return {
        bk: [
            {**f, "fixPayload": dict(f["fixPayload"]) if isinstance(f.get("fixPayload"), dict) else {}}
            for f in flist
        ]
        for bk, flist in buckets.items()
    }
def _deserialize_links(raw: Any) -> Optional[Tuple[Tuple[str, int, int, int, int, int], ...]]:
    if not isinstance(raw, list):
        return None
    out: List[Tuple[str, int, int, int, int, int]] = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) != 6 or not isinstance(row[0], str):
            return None
        out.append((row[0], int(row[1]), int(row[2]), int(row[3]), int(row[4]), int(row[5])))
    return tuple(out)


def _build_local_path_regex(prefixes: Sequence[str]) -> Optional[re.Pattern[str]]:
    cleaned = [re.escape(p if p.endswith("/") else p + "/") for raw in prefixes if (p := str(raw or "").strip()).startswith("/")]
    return re.compile(r"((?:" + "|".join(cleaned) + r")[^\s\"')]+)") if cleaned else None


def _is_bridged_dir(claude_sk: pathlib.Path, agents_sk: pathlib.Path) -> bool:
    try:
        return claude_sk.is_symlink() and os.path.realpath(str(claude_sk)) == os.path.realpath(str(agents_sk))
    except OSError:
        return False


def _iter_workspace_subdirs(
    ws_path: pathlib.Path,
    max_depth: int = 2,
    skip_names: Optional[Iterable[str]] = None,
    *,
    req_cache: Optional[Dict[Any, Any]] = None,
    watched_out: Optional[List[Tuple[str, int, int]]] = None,
) -> List[pathlib.Path]:
    return [
        p
        for p, _ in iter_workspace_skill_subdirs(
            ws_path,
            max_depth=max_depth,
            skip_names=skip_names,
            req_cache=req_cache,
            watched_out=watched_out,
        )
    ]


def _finding(
    fid: str, category: str, title: str, detail: str, path: str, suggested: str, *,
    fixable: bool = False, fix_action: str = "", fix_label: str = "", fix_payload: Optional[Dict[str, Any]] = None,
) -> AuditFinding:
    return {
        "id": fid, "severity": "warn", "category": category, "title": title, "detail": detail,
        "path": path, "suggestedAction": suggested, "fixable": fixable,
        "fixAction": fix_action, "fixLabel": fix_label, "fixPayload": fix_payload or {},
    }


def _check_dangling_symlinks(
    home_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    global_agents_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    settings: Optional[LensSettings] = None,
    *,
    include_global: bool = True,
    req_cache: Optional[Dict[Any, Any]] = None,
    watched_paths: Optional[List[str]] = None,
    watched_links: Optional[List[str]] = None,
    watched_subdir_stats: Optional[List[Tuple[str, int, int, int]]] = None,
) -> List[AuditFinding]:
    cfg = settings or load_settings(home_dir=home_dir)
    skip_names = cfg.get_subdir_skip_names()
    findings: List[AuditFinding] = []
    checked: Set[str] = set()

    def _inspect_link(p: pathlib.Path) -> None:
        p_str = str(p)
        if p_str in checked:
            return
        checked.add(p_str)
        if watched_links is not None:
            watched_links.append(p_str)
        try:
            if not p.is_symlink() or p.exists():
                return
            target = os.readlink(p_str)
        except OSError:
            return
        findings.append(_finding(
            f"audit-dangling-{slugify_id(display_path(p, home_dir))}", "dangling_symlink",
            f"Broken symlink: {p.name}", f"Symlink {display_path(p, home_dir)} points to missing target: {target}",
            p_str, "Remove the broken symlink or point it to a valid path",
            fixable=True, fix_action="remove_dangling_symlink", fix_label="Remove broken symlink", fix_payload={"path": p_str},
        ))

    def _inspect_dir(d: pathlib.Path) -> None:
        d_str = str(d)
        if watched_paths is not None:
            watched_paths.append(d_str)
        try:
            with os.scandir(d_str) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
            return
        for ent in entries:
            try:
                is_sym = ent.is_symlink()
            except OSError:
                is_sym = False
            if is_sym:
                _inspect_link(pathlib.Path(ent.path))

    def _inspect_claude(c_sk: pathlib.Path, a_sk: pathlib.Path) -> None:
        if watched_links is not None:
            watched_links.append(str(c_sk))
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

    if include_global:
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
        for sub_p in _iter_workspace_subdirs(
            wp,
            max_depth=cfg.subdir_max_depth,
            skip_names=skip_names,
            req_cache=req_cache,
            watched_out=watched_subdir_stats,
        ):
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


def _build_global_skill_map(
    home_dir: pathlib.Path,
    global_agents_dir: pathlib.Path,
    gemini_dir: Optional[pathlib.Path] = None,
    *,
    watched_out: Optional[List[str]] = None,
) -> Dict[str, Tuple[pathlib.Path, str]]:
    global_map: Dict[str, Tuple[pathlib.Path, str]] = {}
    g_dir = global_agents_dir / "skills"
    if watched_out is not None:
        watched_out.extend([str(global_agents_dir), str(g_dir)])
    try:
        if g_dir.is_dir():
            for e in sorted(g_dir.iterdir(), key=lambda x: x.name):
                if not e.name.startswith("."):
                    if watched_out is not None:
                        watched_out.extend([str(e), str(e / "SKILL.md")])
                    try:
                        if (e.resolve() / "SKILL.md").is_file():
                            global_map[e.name] = (e, os.path.realpath(str(e)))
                    except OSError:
                        continue
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    if gemini_dir is not None:
        sk_json = gemini_dir / "config" / "skills.json"
        if watched_out is not None:
            watched_out.extend([str(gemini_dir / "config"), str(sk_json)])
            raw_entries = (safe_load_json(sk_json) or {}).get("entries")
            if isinstance(raw_entries, list):
                for ent in raw_entries:
                    raw_p = ent.get("path") if isinstance(ent, dict) else (ent if isinstance(ent, str) else None)
                    if isinstance(raw_p, str) and raw_p.strip():
                        edir = expand_home_path(raw_p.strip(), home_dir)
                        edir = edir if edir.is_absolute() else (gemini_dir / "config" / edir)
                        watched_out.append(str(edir))
        for slug, sk_dir, _ in iter_skills_from_manifest(sk_json, gemini_dir / "config", home_dir, skip_symlinks=True):
            if watched_out is not None:
                watched_out.extend([str(sk_dir.parent), str(sk_dir), str(sk_dir / "SKILL.md")])
            if slug not in global_map:
                try:
                    if (sk_dir / "SKILL.md").is_file():
                        global_map[slug] = (sk_dir, os.path.realpath(str(sk_dir)))
                except OSError:
                    continue
    return global_map


def _check_skill_shadow_conflicts(
    home_dir: pathlib.Path,
    global_agents_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    gemini_dir: Optional[pathlib.Path] = None,
    *,
    global_map: Optional[Dict[str, Tuple[pathlib.Path, str]]] = None,
    watched_paths: Optional[List[str]] = None,
) -> List[AuditFinding]:
    eff_global_map = global_map if global_map is not None else _build_global_skill_map(home_dir, global_agents_dir, gemini_dir)
    if not eff_global_map:
        return []
    findings: List[AuditFinding] = []
    for ws in workspaces:
        ws_sk_dir = pathlib.Path(ws["fullPath"]) / ".agents" / "skills"
        if watched_paths is not None:
            watched_paths.append(str(ws_sk_dir))
        try:
            entries = sorted(ws_sk_dir.iterdir(), key=lambda x: x.name) if ws_sk_dir.is_dir() else []
        except OSError:
            continue
        for e in entries:
            if e.name.startswith(".") or e.name not in eff_global_map:
                continue
            if watched_paths is not None:
                watched_paths.extend([str(e), str(e / "SKILL.md"), str(e / ".agent-lens-managed.json")])
            try:
                if not (e.resolve() / "SKILL.md").is_file():
                    continue
                ws_real = os.path.realpath(str(e))
            except OSError:
                continue
            g_entry, g_real = eff_global_map[e.name]
            if watched_paths is not None:
                watched_paths.extend([str(pathlib.Path(g_real) / "SKILL.md"), str(pathlib.Path(g_real) / ".agent-lens-managed.json")])
            if ws_real != g_real and not _is_clean_managed_copy(e, g_real):
                findings.append(_finding(
                    f"audit-shadow-{slugify_id(ws['id'] + '-' + e.name)}", "skill_shadow_conflict",
                    f"Shadowed skill: {e.name} ({ws['label']})",
                    f"Global {display_path(g_entry, home_dir)} (target {display_path(pathlib.Path(g_real), home_dir)}) and workspace {display_path(e, home_dir)} (target {display_path(pathlib.Path(ws_real), home_dir)}) point to different copies; workspace may shadow global.",
                    str(e / "SKILL.md"), "Review and unify mount sources in Manage -> Skills",
                ))
    return findings


def _check_manifest_path_errors(
    home_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    settings: Optional[LensSettings] = None,
    *,
    include_global: bool = True,
    req_cache: Optional[Dict[Any, Any]] = None,
    watched_paths: Optional[List[str]] = None,
    watched_subdir_stats: Optional[List[Tuple[str, int, int, int]]] = None,
) -> List[AuditFinding]:
    cfg = settings or load_settings(home_dir=home_dir)
    findings: List[AuditFinding] = []
    if include_global:
        g_manifest = gemini_dir / "config" / "skills.json"
        if watched_paths is not None:
            watched_paths.append(str(g_manifest))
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
        cands = [
            ws_p / ".agents" / "skills.json",
            *(
                s / ".agents" / "skills.json"
                for s in _iter_workspace_subdirs(
                    ws_p,
                    max_depth=cfg.subdir_max_depth,
                    skip_names=cfg.get_subdir_skip_names(),
                    req_cache=req_cache,
                    watched_out=watched_subdir_stats,
                )
            ),
        ]
        for mp in cands:
            if watched_paths is not None:
                watched_paths.append(str(mp))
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


def _check_symlinked_antigravity_skills(
    home_dir: pathlib.Path,
    gemini_dir: pathlib.Path,
    global_agents_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    settings: Optional[LensSettings] = None,
    *,
    include_global: bool = True,
    req_cache: Optional[Dict[Any, Any]] = None,
    watched_paths: Optional[List[str]] = None,
    watched_links: Optional[List[str]] = None,
    watched_subdir_stats: Optional[List[Tuple[str, int, int, int]]] = None,
) -> List[AuditFinding]:
    cfg = settings or load_settings(home_dir=home_dir)
    findings: List[AuditFinding] = []
    seen: Set[str] = set()

    def _scan_pair(skills_dir: pathlib.Path, manifest_path: pathlib.Path, is_global: bool) -> None:
        sk_str = str(skills_dir)
        if watched_paths is not None:
            watched_paths.extend([sk_str, str(manifest_path)])
        try:
            with os.scandir(sk_str) as it:
                entries = sorted(it, key=lambda x: x.name)
        except OSError:
            return
        declared: Set[str] = set()
        if is_global:
            for _, sk_dir, _ in iter_skills_from_manifest(manifest_path, manifest_path.parent, home_dir, skip_symlinks=True):
                try:
                    real_sk = os.path.realpath(str(sk_dir))
                    declared.add(real_sk)
                    if watched_paths is not None:
                        watched_paths.append(real_sk)
                except OSError:
                    continue
        for ent in entries:
            if ent.name.startswith("."):
                continue
            try:
                if not ent.is_symlink():
                    continue
            except OSError:
                continue
            e = pathlib.Path(ent.path)
            e_str = str(e)
            if watched_links is not None:
                watched_links.append(e_str)
            if e_str in seen:
                continue
            try:
                if not e.exists():
                    continue
                canon = pathlib.Path(os.path.realpath(e_str))
                if watched_paths is not None:
                    watched_paths.append(str(canon / "SKILL.md"))
                if not (canon / "SKILL.md").is_file():
                    continue
            except OSError:
                continue
            if is_global and str(canon) in declared:
                continue
            seen.add(e_str)
            detail, fix_lbl, sugg = (
                (f"Antigravity directory scanner skips symlinked directories ({display_path(e, home_dir)}). Declare it in {display_path(manifest_path, home_dir)} via absolute path + include_only.", "Migrate to skills.json", "Declare this skill in global skills.json using absolute path + include_only")
                if is_global else
                (f"Antigravity skips or rejects workspace skill symlinks ({display_path(e, home_dir)}). Convert to a managed copy inside the workspace (synced automatically on update).", "Convert to managed copy", "Replace workspace symlink with a Backread managed copy")
            )
            findings.append(_finding(
                f"audit-symlink-skill-{slugify_id(display_path(e, home_dir))}", "symlink_skill_ignored",
                f"Symlinked skill may be ignored: {e.name}", detail, str(e / "SKILL.md"), sugg,
                fixable=True, fix_action="migrate_skill_symlink_to_manifest", fix_label=fix_lbl,
                fix_payload={"manifestPath": str(manifest_path), "symlinkPath": e_str, "canonicalPath": str(canon), "slug": canon.name, "isGlobal": is_global},
            ))

    if include_global:
        _scan_pair(global_agents_dir / "skills", gemini_dir / "config" / "skills.json", is_global=True)
    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        _scan_pair(wp / ".agents" / "skills", wp / ".agents" / "skills.json", is_global=False)
        for sub_p in _iter_workspace_subdirs(
            wp,
            max_depth=cfg.subdir_max_depth,
            skip_names=cfg.get_subdir_skip_names(),
            req_cache=req_cache,
            watched_out=watched_subdir_stats,
        ):
            _scan_pair(sub_p / ".agents" / "skills", sub_p / ".agents" / "skills.json", is_global=False)
    return findings


def _check_legacy_retired_configs(
    home_dir: pathlib.Path,
    *,
    settings: Optional[LensSettings] = None,
    targets: Optional[Sequence[Tuple[str, str]]] = None,
) -> List[AuditFinding]:
    cfg = settings or load_settings(home_dir=home_dir)
    eff_targets = list(targets) if targets is not None else list(cfg.retired_config_targets)
    if not eff_targets:
        return []
    findings: List[AuditFinding] = []
    for raw_target, reason in eff_targets:
        raw_clean = str(raw_target or "").strip()
        if not raw_clean:
            continue
        if raw_clean.startswith(("~/", "/")) or raw_clean == "~":
            target = expand_home_path(raw_clean, home_dir)
        else:
            target = home_dir / raw_clean
        try:
            present = target.exists() or target.is_symlink()
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
            continue
        if not present:
            continue
        disp = display_path(target, home_dir)
        findings.append(_finding(
            f"audit-legacy-config-{slugify_id(raw_clean)}",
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


def _check_adk_ssh_alias_drift(
    home_dir: pathlib.Path,
    *,
    settings: Optional[LensSettings] = None,
    ssh_alias_configs: Optional[Sequence[Tuple[str, str]]] = None,
    scan_failures: Optional[List[Dict[str, str]]] = None,
) -> List[AuditFinding]:
    """Check user-configured JSON connection files for raw IPv4 or undefined SSH aliases."""
    cfg = settings or load_settings(home_dir=home_dir)
    configs = list(ssh_alias_configs) if ssh_alias_configs is not None else list(cfg.ssh_alias_configs)
    if not configs:
        return []

    ssh_patterns = _collect_ssh_config_patterns(home_dir)
    findings: List[AuditFinding] = []
    for raw_path, raw_label in configs:
        cfg_path = expand_home_path(raw_path, home_dir) if raw_path.startswith(("~/", "/")) else (home_dir / raw_path)
        disp_cfg = display_path(cfg_path, home_dir)
        try:
            present = cfg_path.exists() or cfg_path.is_symlink()
        except OSError:
            if scan_failures is not None:
                scan_failures.append({
                    "scope": "config_parse",
                    "keyPrefix": "",
                    "displayPath": disp_cfg,
                    "repoRoot": "",
                    "error": "ssh_config_stat_failed",
                })
            continue
        if not present:
            continue
        try:
            is_reg = cfg_path.is_file()
        except OSError:
            is_reg = False
        cfg_data = safe_load_json(cfg_path) if is_reg else None
        if not isinstance(cfg_data, dict):
            if scan_failures is not None:
                scan_failures.append({
                    "scope": "config_parse",
                    "keyPrefix": "",
                    "displayPath": disp_cfg,
                    "repoRoot": "",
                    "error": "ssh_config_json_parse_or_read_failed",
                })
            continue
        host_obj = cfg_data.get("host")
        connections = host_obj.get("connections") if isinstance(host_obj, dict) else None
        if not isinstance(connections, dict):
            connections = cfg_data.get("connections") if isinstance(cfg_data.get("connections"), dict) else None
        if not isinstance(connections, dict) or not connections:
            continue

        label = str(raw_label or "SSH config").strip() or "SSH config"
        path_sig = hashlib.sha256(disp_cfg.encode("utf-8", errors="replace")).hexdigest()[:8]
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
                    f"audit-ssh-raw-ip-{slugify_id(label + '-' + conn_name)}-{path_sig}",
                    "adk_ssh_alias_drift",
                    f"{label} connection uses raw IPv4 address: {conn_name}",
                    f"Connection '{conn_name}' in {disp_cfg} sets ssh_alias to a raw IPv4 address instead of a named SSH Host alias.",
                    str(cfg_path),
                    f"Define a named Host entry in ~/.ssh/config (or ~/.ssh/config.d/*.conf) and reference that alias in {disp_cfg}",
                ))
                continue
            if ssh_patterns is not None and not (_matches_ssh_alias(host_part, ssh_patterns) or _matches_ssh_alias(raw_alias, ssh_patterns)):
                findings.append(_finding(
                    f"audit-ssh-missing-{slugify_id(label + '-' + conn_name)}-{path_sig}",
                    "adk_ssh_alias_drift",
                    f"{label} SSH alias not defined in SSH config: {host_part}",
                    f"Connection '{conn_name}' in {disp_cfg} references SSH alias '{host_part}', which is not defined in ~/.ssh/config or ~/.ssh/config.d/*.conf.",
                    str(cfg_path),
                    f"Add a matching Host stanza to ~/.ssh/config (or ~/.ssh/config.d/*.conf) or update ssh_alias in {disp_cfg}",
                ))
    return findings


def _parse_semver(raw: str) -> Optional[Tuple[int, int, int]]:
    m = _SEMVER_RE.search(raw)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _detect_installed_tool_version(
    home_dir: pathlib.Path,
    *,
    version_dirs: Sequence[str] = (),
    version_cmd: str = "",
    override: Optional[str] = None,
    probe_errors: Optional[List[str]] = None,
) -> Optional[Tuple[int, int, int]]:
    if override:
        return _parse_semver(override)
    versions: List[Tuple[int, int, int]] = []
    for raw_dir in version_dirs:
        base = expand_home_path(raw_dir, home_dir) if raw_dir.startswith(("~/", "/")) else (home_dir / raw_dir)
        for scan_dir in (base, base / "releases"):
            try:
                if not scan_dir.is_dir():
                    continue
                for entry in scan_dir.iterdir():
                    ver = _parse_semver(entry.name)
                    if ver is not None:
                        versions.append(ver)
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
                if probe_errors is not None:
                    probe_errors.append(f"version_dir_unreadable:{type(exc).__name__}")
    if versions:
        return max(versions)
    try:
        is_real_home = home_dir.resolve() == pathlib.Path.home().resolve()
    except OSError:
        is_real_home = False
    if is_real_home and version_cmd and (tool_bin := shutil.which(version_cmd)):
        try:
            proc = subprocess.run(
                [tool_bin, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode != 0:
                if probe_errors is not None:
                    probe_errors.append(f"version_cmd_rc_{proc.returncode}")
            ver = _parse_semver(proc.stdout or proc.stderr or "")
            if ver is not None:
                return ver
            if proc.returncode == 0 and probe_errors is not None:
                probe_errors.append("version_cmd_unparseable")
        except (OSError, subprocess.SubprocessError) as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
            if probe_errors is not None:
                probe_errors.append(f"version_cmd_failed:{type(exc).__name__}")
    return None


def _extract_tool_doc_versions(text: str, names: Sequence[str]) -> List[Tuple[int, int, int]]:
    cleaned = [re.escape(n.strip()) for n in names if isinstance(n, str) and n.strip()]
    if not cleaned:
        return []
    alt = "|".join(cleaned)
    pat_before = re.compile(rf"(?i)(?:{alt})[^\n]{{0,40}}?\bv?(\d+\.\d+\.\d+)\b")
    pat_after = re.compile(rf"(?i)\bv?(\d+\.\d+\.\d+)\b[^\n]{{0,20}}?(?:{alt})")
    found: List[Tuple[int, int, int]] = []
    for pat in (pat_before, pat_after):
        for m in pat.finditer(text):
            ver = _parse_semver(m.group(1))
            if ver is not None:
                found.append(ver)
    return found


def _check_work_repo_adk_drift(
    home_dir: pathlib.Path,
    workspaces: Sequence[WorkspaceNode],
    installed_adk_version: Optional[str] = None,
    *,
    settings: Optional[LensSettings] = None,
    rules: Optional[Sequence[Dict[str, Any]]] = None,
    scan_failures: Optional[List[Dict[str, str]]] = None,
) -> List[AuditFinding]:
    """Check user-configured workspace doc version drift and missing AGENTS.md entry triggers."""
    cfg = settings or load_settings(home_dir=home_dir)
    eff_rules = list(rules) if rules is not None else list(cfg.work_repo_drift_rules)
    if not eff_rules:
        return []
    findings: List[AuditFinding] = []
    for r_idx, rule in enumerate(eff_rules):
        if not isinstance(rule, dict):
            continue
        doc_rel = str(rule.get("docPath") or "").strip()
        tool_name = str(rule.get("toolName") or "").strip() or "Tool"
        aliases = list(rule.get("toolAliases") or ())
        if tool_name and tool_name not in aliases:
            aliases.insert(0, tool_name)
        vdirs = tuple(str(x) for x in (rule.get("versionDirs") or ()) if str(x).strip())
        vcmd = str(rule.get("versionCmd") or "").strip()
        ver_probe_errors: List[str] = []
        installed_ver = (
            _detect_installed_tool_version(
                home_dir,
                version_dirs=vdirs,
                version_cmd=vcmd,
                override=installed_adk_version,
                probe_errors=ver_probe_errors,
            )
            if doc_rel
            else None
        )
        if doc_rel and installed_ver is None and ver_probe_errors and scan_failures is not None:
            scan_failures.append({
                "scope": "audit_drift",
                "keyPrefix": f"audit:audit-work-doc-ver-{r_idx}-",
                "displayPath": "",
                "repoRoot": "",
                "error": ver_probe_errors[0],
            })
        installed_str = f"{installed_ver[0]}.{installed_ver[1]}.{installed_ver[2]}" if installed_ver else ""
        trig = rule.get("missingAgentsTrigger") if isinstance(rule.get("missingAgentsTrigger"), dict) else None
        trig_src = str(trig.get("sourceFile") or "").strip() if trig else ""
        trig_needle = str(trig.get("contains") or "").strip() if trig else ""

        for ws in workspaces:
            wp = pathlib.Path(ws["fullPath"])
            if doc_rel and installed_ver is not None:
                doc_file = wp / doc_rel
                try:
                    if doc_file.is_file():
                        doc_text = doc_file.read_text(encoding="utf-8", errors="replace")
                        pinned = _extract_tool_doc_versions(doc_text, aliases)
                        if pinned:
                            max_pinned = max(pinned)
                            if max_pinned < installed_ver:
                                pinned_str = f"{max_pinned[0]}.{max_pinned[1]}.{max_pinned[2]}"
                                findings.append(_finding(
                                    f"audit-work-doc-ver-{r_idx}-{slugify_id(ws['id'])}",
                                    "work_repo_adk_drift",
                                    f"Outdated {tool_name} version in {ws['label']} docs ({pinned_str} < {installed_str})",
                                    f"{display_path(doc_file, home_dir)} pins {tool_name} {pinned_str}, while installed {tool_name} is {installed_str}.",
                                    str(doc_file),
                                    f"Update {doc_rel} to align with the installed {tool_name} version",
                                ))
                except OSError as exc:
                    _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
                    if scan_failures is not None:
                        scan_failures.append({
                            "scope": "config_parse",
                            "keyPrefix": f"audit:audit-work-doc-ver-{r_idx}-{slugify_id(ws['id'])}",
                            "displayPath": display_path(doc_file, home_dir),
                            "repoRoot": "",
                            "error": f"work_doc_read_failed:{type(exc).__name__}",
                        })

            if trig_src and trig_needle:
                src_file = wp / trig_src
                agents_md = wp / "AGENTS.md"
                try:
                    if src_file.is_file() and not agents_md.exists() and not agents_md.is_symlink():
                        src_text = src_file.read_text(encoding="utf-8", errors="replace")
                        if trig_needle in src_text:
                            findings.append(_finding(
                                f"audit-work-missing-agents-{r_idx}-{slugify_id(ws['id'])}",
                                "work_repo_adk_drift",
                                f"Missing AGENTS.md entry in {ws['label']}",
                                f"{display_path(src_file, home_dir)} references {trig_needle}, but the workspace has no AGENTS.md entry file.",
                                str(src_file),
                                f"Add a concise AGENTS.md entry file (or bridge to {trig_src}) so multi-agent sessions discover project rules",
                            ))
                except OSError as exc:
                    _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
                    if scan_failures is not None:
                        scan_failures.append({
                            "scope": "config_parse",
                            "keyPrefix": f"audit:audit-work-missing-agents-{r_idx}-{slugify_id(ws['id'])}",
                            "displayPath": display_path(src_file, home_dir),
                            "repoRoot": "",
                            "error": f"work_src_read_failed:{type(exc).__name__}",
                        })
    return findings


def _filter_workspaces(workspaces: Sequence[WorkspaceNode], workspace_filter: Optional[Collection[str]]) -> List[WorkspaceNode]:
    if workspace_filter is None:
        return list(workspaces)
    tokens = {str(x).strip() for x in workspace_filter if str(x).strip()}
    if not tokens:
        return []
    reals: Set[str] = set()
    for tok in tokens:
        if "/" in tok or os.sep in tok:
            try:
                reals.add(os.path.realpath(tok))
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    matched: List[WorkspaceNode] = []
    for ws in workspaces:
        wid = str(ws.get("id") or "")
        wfp = str(ws.get("fullPath") or "")
        if wid in tokens or wfp in tokens:
            matched.append(ws)
            continue
        if wfp and reals:
            try:
                if os.path.realpath(wfp) in reals:
                    matched.append(ws)
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return matched


def _collect_global_watch_extras(
    home: pathlib.Path,
    gdir: pathlib.Path,
    cfg: LensSettings,
    g_paths: List[str],
    g_links: List[str],
) -> None:
    pdir = gdir / "config" / "projects"
    g_paths.append(str(pdir))
    try:
        if pdir.is_dir():
            for pf in sorted(pdir.glob("*.json"), key=lambda x: x.name):
                g_paths.append(str(pf))
                data = safe_load_json(pf)
                resources = (data.get("projectResources") or {}).get("resources") if isinstance(data, dict) and isinstance(data.get("projectResources"), dict) else None
                if isinstance(resources, list):
                    for res in resources:
                        if isinstance(res, dict):
                            uri = res.get("folderUri") or (res["gitFolder"].get("folderUri") if isinstance(res.get("gitFolder"), dict) else None)
                            target = uri_to_path(uri) if isinstance(uri, str) else None
                            if target is not None:
                                g_paths.append(str(target))
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    config_json = gdir / "config" / "config.json"
    g_paths.append(str(config_json))
    cfg_data = safe_load_json(config_json)
    allow = ((cfg_data or {}).get("userSettings") or {}).get("globalPermissionGrants", {}).get("allow") if isinstance(cfg_data, dict) and isinstance(cfg_data.get("userSettings"), dict) and isinstance(cfg_data["userSettings"].get("globalPermissionGrants"), dict) else None
    if isinstance(allow, list):
        lp_re = _build_local_path_regex(cfg.local_path_prefixes)
        for entry in allow:
            if not isinstance(entry, str) or not (g := entry.strip()):
                continue
            if (mf := _GRANT_PATH_CALL_RE.match(g)):
                g_paths.append(mf.group(1))
            elif (mc := _GRANT_CMD_RE.match(g)):
                cmd_body = mc.group(1).strip()
                if not (cmd_body.startswith("ssh ") or " ssh " in cmd_body):
                    try:
                        tokens = shlex.split(cmd_body)
                    except ValueError:
                        tokens = cmd_body.split()
                    if tokens and tokens[0].startswith("/"):
                        g_paths.append(tokens[0])
                    if lp_re is not None:
                        for mp in lp_re.finditer(cmd_body):
                            g_paths.append(mp.group(1).rstrip(",;"))

    for mcp_path in (gdir / "config" / "mcp_config.json", gdir / "antigravity" / "mcp_config.json"):
        g_paths.append(str(mcp_path))
        servers = (safe_load_json(mcp_path) or {}).get("mcpServers")
        if isinstance(servers, dict):
            for srv_cfg in servers.values():
                if not isinstance(srv_cfg, dict):
                    continue
                if (cmd := str(srv_cfg.get("command") or "").strip()).startswith("/"):
                    g_paths.append(cmd)
                for arg in (srv_cfg.get("args") if isinstance(srv_cfg.get("args"), list) else ()):
                    if isinstance(arg, str) and (a := arg.strip()).startswith("/") and a.lower().endswith(_SCRIPT_SUFFIXES):
                        g_paths.append(a)

    for raw_target, _ in cfg.retired_config_targets:
        raw_clean = str(raw_target or "").strip()
        if raw_clean:
            target = expand_home_path(raw_clean, home) if (raw_clean.startswith(("~/", "/")) or raw_clean == "~") else (home / raw_clean)
            g_links.append(str(target))

    if cfg.ssh_alias_configs:
        ssh_dir = home / ".ssh"
        g_paths.extend([str(ssh_dir / "config"), str(ssh_dir / "config.d")])
        try:
            if (conf_d := ssh_dir / "config.d").is_dir():
                for p in sorted(conf_d.glob("*.conf"), key=lambda x: x.name):
                    g_paths.append(str(p))
        except OSError as exc:
            _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
        for raw_path, _ in cfg.ssh_alias_configs:
            cfg_p = expand_home_path(raw_path, home) if raw_path.startswith(("~/", "/")) else (home / raw_path)
            g_links.append(str(cfg_p))


def _validate_audit_slices_batch(
    home: pathlib.Path,
    all_keys: Sequence[str],
    pc_hits: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Validate all candidate audit slices (mem + parse_cache) in ONE single batched stat+lstat pass."""
    candidates: Dict[str, Tuple[Tuple[Tuple[str, int, int], ...], Tuple[Tuple[str, int, int, int, int, int], ...], Dict[str, Any], bool]] = {}
    with _AUDIT_CACHE_LOCK:
        for k in all_keys:
            if not k:
                continue
            hit = _AUDIT_MEM_CACHE.get(k)
            if hit is not None:
                candidates[k] = (hit[0], hit[1], hit[2], False)
    for k in all_keys:
        if not k or k in candidates:
            continue
        pc_entry = pc_hits.get(k)
        if isinstance(pc_entry, dict) and isinstance(pc_entry.get("buckets"), dict):
            w_stats = _deserialize_stats(pc_entry.get("watchedStats"))
            w_links = _deserialize_links(pc_entry.get("watchedLinks"))
            if w_stats is not None and w_links is not None:
                candidates[k] = (w_stats, w_links, pc_entry["buckets"], True)
    if not candidates:
        return {}

    union_stat_paths: List[str] = []
    union_link_paths: List[str] = []
    for w_stats, w_links, _, _ in candidates.values():
        for p, _, _, _ in w_stats:
            union_stat_paths.append(p)
        for row in w_links:
            union_link_paths.append(row[0])

    cur_stats = batch_stat_map(union_stat_paths, home_dir=home) if union_stat_paths else {}
    cur_links = batch_link_sig_map(union_link_paths, home_dir=home) if union_link_paths else {}

    valid: Dict[str, Dict[str, Any]] = {}
    promote_mem: List[Tuple[str, Tuple[Tuple[str, int, int, int], ...], Tuple[Tuple[str, int, int, int, int, int], ...], Dict[str, Any]]] = []
    for k, (w_stats, w_links, buckets, from_pc) in candidates.items():
        ok = True
        for p, mt, sz, md in w_stats:
            cur = cur_stats.get(p)
            if cur is None or cur[0] != mt or cur[1] != sz or cur[2] != md:
                ok = False
                break
        if ok:
            for p, knd, lmt, lsz, smt, ssz in w_links:
                cur_l = cur_links.get(p)
                if cur_l is None or cur_l != (knd, lmt, lsz, smt, ssz):
                    ok = False
                    break
        if ok:
            valid[k] = _clone_audit_buckets(buckets)
            if from_pc:
                promote_mem.append((k, w_stats, w_links, buckets))

    if promote_mem:
        with _AUDIT_CACHE_LOCK:
            if len(_AUDIT_MEM_CACHE) + len(promote_mem) >= _MAX_AUDIT_MEM_ENTRIES:
                _AUDIT_MEM_CACHE.clear()
            for k, w_stats, w_links, buckets in promote_mem:
                _AUDIT_MEM_CACHE[k] = (w_stats, w_links, buckets)
    return valid


def _hash_key_obj(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()[:32]


def run_audit(
    home_dir: Optional[pathlib.Path] = None,
    code_root: Optional[pathlib.Path] = None,
    global_agents_dir: Optional[pathlib.Path] = None,
    gemini_dir: Optional[pathlib.Path] = None,
    workspaces: Optional[Sequence[WorkspaceNode]] = None,
    settings: Optional[LensSettings] = None,
    scan_failures: Optional[List[Dict[str, str]]] = None,
    workspace_filter: Optional[Collection[str]] = None,
) -> List[AuditFinding]:
    home = (home_dir or pathlib.Path.home()).expanduser()
    gagents, gdir = (global_agents_dir or (home / ".agents")).expanduser(), (gemini_dir or (home / ".gemini")).expanduser()
    fast_full_key = None
    if settings is None and workspaces is not None and load_settings is _ORIG_LOAD_SETTINGS:
        ws_pre = _filter_workspaces(list(workspaces), workspace_filter)
        fast_full_key = (
            str(home),
            str(code_root or ""),
            str(gagents),
            str(gdir),
            tuple([(w.get("id") or "", w.get("label") or "", w.get("fullPath") or "") for w in ws_pre]),
        )
        with _AUDIT_CACHE_LOCK:
            fast_mem = _AUDIT_FULL_FAST_CACHE.get(fast_full_key)
        if fast_mem is not None and batch_stats_match(fast_mem[0], home_dir=home) and _links_still_match(fast_mem[1]):
            return _clone_audit_buckets(fast_mem[2])["all"]

    cfg = settings or load_settings(home_dir=home, cli_overrides={"code_root": code_root} if code_root is not None else None)
    all_ws = list(workspaces) if workspaces is not None else scan_workspaces(home, cfg.code_root, gdir, settings=cfg)
    ws_list = _filter_workspaces(all_ws, workspace_filter)

    subdir_req_cache: Dict[Any, Any] = {}
    gsk_watched: List[str] = []
    global_skill_map = _build_global_skill_map(home, gagents, gdir, watched_out=gsk_watched) if ws_list else {}
    global_sk_sig = _hash_key_obj(sorted((k, str(v[0]), v[1]) for k, v in global_skill_map.items()))

    global_cfg_sig = _hash_key_obj({
        "home": str(home),
        "gdir": str(gdir),
        "gagents": str(gagents),
        "dotfiles": [str(p) for p in cfg.get_dotfile_links(home_dir=home, gemini_dir=gdir)],
        "local_prefixes": list(cfg.local_path_prefixes),
        "archived": sorted(cfg.archived_dir_names),
        "retired": [list(x) for x in cfg.retired_config_targets],
        "ssh": [list(x) for x in cfg.ssh_alias_configs],
    })
    g_key = f"g:{global_cfg_sig}"

    skip_sorted = sorted(cfg.get_subdir_skip_names())
    ws_drift_rules = list(cfg.work_repo_drift_rules)
    ws_base_cfg_sig = _hash_key_obj({
        "home": str(home),
        "gdir": str(gdir),
        "depth": cfg.subdir_max_depth,
        "skip": skip_sorted,
        "gsk": global_sk_sig,
    })

    # Always cache per-workspace structural checks (dangling, shadow, manifest, symlink_sk);
    # work_repo_drift_rules are evaluated/cached separately so user drift rules never disable workspace caching!
    ws_keys: List[Tuple[WorkspaceNode, str]] = [
        (
            ws,
            f"w:{_hash_key_obj((ws_base_cfg_sig, str(ws.get('id') or ''), str(ws.get('label') or ''), str(ws.get('fullPath') or '')))}",
        )
        for ws in ws_list
    ]

    drift_key = ""
    if ws_drift_rules and ws_list:
        drift_key = f"d:{_hash_key_obj((str(home), ws_drift_rules, [(str(w.get('id') or ''), str(w.get('label') or ''), str(w.get('fullPath') or '')) for w in ws_list]))}"

    # Fast path for repeated identical full/filtered audit calls (1 cache entry instead of N+2 slices)
    full_key = f"f:{_hash_key_obj((g_key, ws_base_cfg_sig, drift_key, [(str(w.get('id') or ''), str(w.get('label') or ''), str(w.get('fullPath') or '')) for w in ws_list]))}"
    def _store_fast_full(f_stats: Tuple[Tuple[str, int, int, int], ...], f_links: Tuple[Tuple[str, int, int, int, int, int], ...], f_buckets: Dict[str, Any]) -> None:
        if fast_full_key is None:
            return
        extra_fast = [
            str(home / ".config"),
            str(home / ".config" / "agent-lens"),
            str(home / ".config" / "agent-lens" / "settings.json"),
            *gsk_watched,
        ]
        ff_stats = prune_redundant_missing_watched(list(f_stats) + list(batch_stat_sigs(list(dict.fromkeys(extra_fast)), home_dir=home)))
        with _AUDIT_CACHE_LOCK:
            if len(_AUDIT_FULL_FAST_CACHE) >= _MAX_AUDIT_MEM_ENTRIES:
                _AUDIT_FULL_FAST_CACHE.clear()
            _AUDIT_FULL_FAST_CACHE[fast_full_key] = (ff_stats, f_links, f_buckets)

    with _AUDIT_CACHE_LOCK:
        full_mem = _AUDIT_MEM_CACHE.get(full_key)
    if full_mem is not None:
        if batch_stats_match(full_mem[0], home_dir=home) and _links_still_match(full_mem[1]):
            _store_fast_full(full_mem[0], full_mem[1], full_mem[2])
            return _clone_audit_buckets(full_mem[2])["all"]
    else:
        from . import parse_cache as _pc_audit

        full_pc = _pc_audit.cache_get(home, "audit_ws_v1", "3", full_key, "v3")
        if isinstance(full_pc, dict) and isinstance(full_pc.get("buckets"), dict) and isinstance(full_pc["buckets"].get("all"), list):
            fw_stats = _deserialize_stats(full_pc.get("watchedStats"))
            fw_links = _deserialize_links(full_pc.get("watchedLinks"))
            if fw_stats is not None and fw_links is not None and batch_stats_match(fw_stats, home_dir=home) and _links_still_match(fw_links):
                fbuckets = full_pc["buckets"]
                with _AUDIT_CACHE_LOCK:
                    if len(_AUDIT_MEM_CACHE) >= _MAX_AUDIT_MEM_ENTRIES:
                        _AUDIT_MEM_CACHE.clear()
                    _AUDIT_MEM_CACHE[full_key] = (fw_stats, fw_links, fbuckets)
                _store_fast_full(fw_stats, fw_links, fbuckets)
                return _clone_audit_buckets(fbuckets)["all"]

    # Fast check in-memory first; batch fetch only misses from parse_cache
    need_pc: List[Tuple[str, str]] = []
    with _AUDIT_CACHE_LOCK:
        if g_key not in _AUDIT_MEM_CACHE:
            need_pc.append((g_key, "v3"))
        for _, wk in ws_keys:
            if wk not in _AUDIT_MEM_CACHE:
                need_pc.append((wk, "v3"))
        if drift_key and drift_key not in _AUDIT_MEM_CACHE:
            need_pc.append((drift_key, "v3"))
    pc_hits = parse_cache_get_many_compat(home, "audit_ws_v1", "3", need_pc) if need_pc else {}
    pc_puts: List[Tuple[str, str, Any]] = []
    all_slice_keys = [g_key, *(wk for _, wk in ws_keys), *([drift_key] if drift_key else [])]
    valid_slices = _validate_audit_slices_batch(home, all_slice_keys, pc_hits)
    any_failures = False

    # 1. Global slice
    g_buckets = valid_slices.get(g_key)
    if g_buckets is None:
        g_wpaths: List[str] = []
        g_wlinks: List[str] = []
        g_failures: List[Dict[str, str]] = []
        g_buckets = {
            "dangling": _check_dangling_symlinks(
                home, gdir, gagents, (), settings=cfg,
                include_global=True, watched_paths=g_wpaths, watched_links=g_wlinks,
            ),
            "stale_proj": _check_stale_projects(home, gdir),
            "stale_perm": _check_stale_permissions(home, gdir, settings=cfg),
            "broken_mcp": _check_broken_mcp_servers(home, gdir),
            "manifest": _check_manifest_path_errors(
                home, gdir, (), settings=cfg, include_global=True, watched_paths=g_wpaths,
            ),
            "symlink_sk": _check_symlinked_antigravity_skills(
                home, gdir, gagents, (), settings=cfg,
                include_global=True, watched_paths=g_wpaths, watched_links=g_wlinks,
            ),
            "legacy": _check_legacy_retired_configs(home, settings=cfg),
            "ssh_drift": _check_adk_ssh_alias_drift(home, settings=cfg, scan_failures=g_failures),
        }
        if g_failures:
            any_failures = True
            if scan_failures is not None:
                scan_failures.extend(g_failures)
        else:
            _collect_global_watch_extras(home, gdir, cfg, g_wpaths, g_wlinks)
            g_stat_sig = prune_redundant_missing_watched(batch_stat_sigs(list(dict.fromkeys(g_wpaths)), home_dir=home))
            g_link_sig = _batch_link_sigs(g_wlinks, home_dir=home)
            with _AUDIT_CACHE_LOCK:
                if len(_AUDIT_MEM_CACHE) >= _MAX_AUDIT_MEM_ENTRIES:
                    _AUDIT_MEM_CACHE.clear()
                _AUDIT_MEM_CACHE[g_key] = (g_stat_sig, g_link_sig, copy.deepcopy(g_buckets))
            pc_puts.append((
                g_key,
                "v3",
                {
                    "watchedStats": [list(t) for t in g_stat_sig],
                    "watchedLinks": [list(t) for t in g_link_sig],
                    "buckets": g_buckets,
                },
            ))

    # 2. Per-workspace structural slices
    ws_buckets_list: List[Dict[str, List[AuditFinding]]] = []
    for ws, wk in ws_keys:
        wb = valid_slices.get(wk)
        if wb is None:
            w_paths: List[str] = [str(ws["fullPath"])]
            w_links: List[str] = []
            w_sub_stats: List[Tuple[str, int, int]] = []
            w_one = (ws,)
            wb = {
                "dangling": _check_dangling_symlinks(
                    home, gdir, gagents, w_one, settings=cfg,
                    include_global=False, req_cache=subdir_req_cache,
                    watched_paths=w_paths, watched_links=w_links, watched_subdir_stats=w_sub_stats,
                ),
                "shadow": _check_skill_shadow_conflicts(
                    home, gagents, w_one, gemini_dir=gdir,
                    global_map=global_skill_map, watched_paths=w_paths,
                ),
                "manifest": _check_manifest_path_errors(
                    home, gdir, w_one, settings=cfg,
                    include_global=False, req_cache=subdir_req_cache,
                    watched_paths=w_paths, watched_subdir_stats=w_sub_stats,
                ),
                "symlink_sk": _check_symlinked_antigravity_skills(
                    home, gdir, gagents, w_one, settings=cfg,
                    include_global=False, req_cache=subdir_req_cache,
                    watched_paths=w_paths, watched_links=w_links, watched_subdir_stats=w_sub_stats,
                ),
            }
            sub_map = {t[0]: t for t in w_sub_stats}
            extra_paths = [p for p in dict.fromkeys(w_paths) if p not in sub_map]
            extra_sigs = batch_stat_sigs(extra_paths, home_dir=home)
            w_stat_sig = prune_redundant_missing_watched(list(sub_map.values()) + list(extra_sigs))
            w_link_sig = _batch_link_sigs(w_links, home_dir=home)
            with _AUDIT_CACHE_LOCK:
                if len(_AUDIT_MEM_CACHE) >= _MAX_AUDIT_MEM_ENTRIES:
                    _AUDIT_MEM_CACHE.clear()
                _AUDIT_MEM_CACHE[wk] = (w_stat_sig, w_link_sig, copy.deepcopy(wb))
            pc_puts.append((
                wk,
                "v3",
                {
                    "watchedStats": [list(t) for t in w_stat_sig],
                    "watchedLinks": [list(t) for t in w_link_sig],
                    "buckets": wb,
                },
            ))
        ws_buckets_list.append(wb)

    # 3. Work repo drift slice (cached only when all version probes come from watched dirs & zero scan_failures)
    work_drift_findings: List[AuditFinding] = []
    if ws_drift_rules and ws_list:
        d_buckets = valid_slices.get(drift_key) if drift_key else None
        if d_buckets is not None and isinstance(d_buckets.get("work_drift"), list):
            work_drift_findings = d_buckets["work_drift"]
        else:
            d_failures: List[Dict[str, str]] = []
            work_drift_findings = _check_work_repo_adk_drift(home, ws_list, settings=cfg, scan_failures=d_failures)
            if d_failures:
                any_failures = True
                if scan_failures is not None:
                    scan_failures.extend(d_failures)
            elif drift_key:
                # Only cache if no rule relied purely on an external CLI versionCmd (unwatched binary output)
                can_cache_drift = all(
                    not (str(r.get("docPath") or "").strip() and str(r.get("versionCmd") or "").strip() and not (r.get("versionDirs") or ()))
                    for r in ws_drift_rules
                    if isinstance(r, dict)
                )
                if can_cache_drift:
                    d_paths: List[str] = []
                    d_links: List[str] = []
                    for r in ws_drift_rules:
                        if not isinstance(r, dict):
                            continue
                        doc_rel = str(r.get("docPath") or "").strip()
                        for raw_dir in (r.get("versionDirs") or ()):
                            if not str(raw_dir).strip():
                                continue
                            base_v = expand_home_path(str(raw_dir), home) if str(raw_dir).startswith(("~/", "/")) else (home / str(raw_dir))
                            d_paths.extend([str(base_v), str(base_v / "releases")])
                        trig = r.get("missingAgentsTrigger") if isinstance(r.get("missingAgentsTrigger"), dict) else None
                        trig_src = str(trig.get("sourceFile") or "").strip() if trig else ""
                        for ws in ws_list:
                            wp = pathlib.Path(ws["fullPath"])
                            d_paths.append(str(wp))
                            if doc_rel:
                                doc_p = wp / doc_rel
                                d_paths.extend([str(doc_p.parent), str(doc_p)])
                            if trig_src:
                                src_p = wp / trig_src
                                d_paths.extend([str(src_p.parent), str(src_p)])
                                d_links.append(str(wp / "AGENTS.md"))
                    d_stat_sig = prune_redundant_missing_watched(batch_stat_sigs(list(dict.fromkeys(d_paths)), home_dir=home))
                    d_link_sig = _batch_link_sigs(d_links, home_dir=home)
                    d_payload = {"work_drift": work_drift_findings}
                    with _AUDIT_CACHE_LOCK:
                        if len(_AUDIT_MEM_CACHE) >= _MAX_AUDIT_MEM_ENTRIES:
                            _AUDIT_MEM_CACHE.clear()
                        _AUDIT_MEM_CACHE[drift_key] = (d_stat_sig, d_link_sig, copy.deepcopy(d_payload))
                    pc_puts.append((
                        drift_key,
                        "v3",
                        {
                            "watchedStats": [list(t) for t in d_stat_sig],
                            "watchedLinks": [list(t) for t in d_link_sig],
                            "buckets": d_payload,
                        },
                    ))

    # Assemble in exact baseline order with cross-slice deduplication for dangling & symlink_sk
    dangling_out: List[AuditFinding] = []
    seen_dangling: Set[str] = set()
    for f in g_buckets["dangling"]:
        fp = str(f.get("path") or "")
        if fp not in seen_dangling:
            seen_dangling.add(fp)
            dangling_out.append(f)
    for wb in ws_buckets_list:
        for f in wb["dangling"]:
            fp = str(f.get("path") or "")
            if fp not in seen_dangling:
                seen_dangling.add(fp)
                dangling_out.append(f)

    symlink_out: List[AuditFinding] = []
    seen_sym: Set[str] = set()
    for f in g_buckets["symlink_sk"]:
        fp = str((f.get("fixPayload") or {}).get("symlinkPath") or f.get("path") or "")
        if fp not in seen_sym:
            seen_sym.add(fp)
            symlink_out.append(f)
    for wb in ws_buckets_list:
        for f in wb["symlink_sk"]:
            fp = str((f.get("fixPayload") or {}).get("symlinkPath") or f.get("path") or "")
            if fp not in seen_sym:
                seen_sym.add(fp)
                symlink_out.append(f)

    assembled = [
        *dangling_out,
        *g_buckets["stale_proj"],
        *g_buckets["stale_perm"],
        *g_buckets["broken_mcp"],
        *(f for wb in ws_buckets_list for f in wb["shadow"]),
        *g_buckets["manifest"],
        *(f for wb in ws_buckets_list for f in wb["manifest"]),
        *symlink_out,
        *g_buckets["legacy"],
        *g_buckets["ssh_drift"],
        *work_drift_findings,
    ]

    # Store combined full/filtered entry when every slice succeeded and is cached (0 scan failures)
    if not any_failures:
        comb_stats: Dict[str, Tuple[str, int, int, int]] = {}
        comb_links: Dict[str, Tuple[str, int, int, int, int, int]] = {}
        all_cached = True
        with _AUDIT_CACHE_LOCK:
            for sk in all_slice_keys:
                ent = _AUDIT_MEM_CACHE.get(sk)
                if ent is None:
                    all_cached = False
                    break
                for row in ent[0]:
                    comb_stats[row[0]] = row
                for lrow in ent[1]:
                    comb_links[lrow[0]] = lrow
            if all_cached:
                f_stat_sig = prune_redundant_missing_watched(list(comb_stats.values()))
                f_link_sig = tuple(comb_links.values())
                f_buckets = {"all": assembled}
                f_buckets_cloned = _clone_audit_buckets(f_buckets)
                if len(_AUDIT_MEM_CACHE) >= _MAX_AUDIT_MEM_ENTRIES:
                    _AUDIT_MEM_CACHE.clear()
                _AUDIT_MEM_CACHE[full_key] = (f_stat_sig, f_link_sig, f_buckets_cloned)
                pc_puts.append((
                    full_key,
                    "v3",
                    {
                        "watchedStats": [list(t) for t in f_stat_sig],
                        "watchedLinks": [list(t) for t in f_link_sig],
                        "buckets": f_buckets,
                    },
                ))
        if all_cached:
            _store_fast_full(f_stat_sig, f_link_sig, f_buckets_cloned)

    if pc_puts:
        parse_cache_put_many_compat(home, "audit_ws_v1", "3", pc_puts)

    return assembled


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
