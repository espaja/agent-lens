"""Dynamic read-only scanner for Antigravity global baseline and live workspace mounts."""

from __future__ import annotations

import copy
import fnmatch
import json
import logging
import os
import pathlib
import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .origin import load_official_plugins_index, resolve_mcp_origin, resolve_plugin_origin, resolve_rule_origin, resolve_skill_origin
from .schema import (
    GlobalItem,
    MountItem,
    WorkspaceNode,
    display_path,
    expand_home_path,
    line_count,
    parse_skill_desc,
    read_excerpt,
    safe_load_json,
    slugify_id,
    to_file_url,
    uri_to_path,
)
from .settings import DEFAULT_SETTINGS, LensSettings, load_settings

_LOG = logging.getLogger(__name__)
ARCHIVED_DIR_NAMES = frozenset(name.lower() for name in DEFAULT_SETTINGS["workspaces"]["archivedDirNames"])
_WORKSPACE_MARKERS = (".git", "AGENTS.md", "GEMINI.md", ".agents")
DEFAULT_RULES_TOKEN_BUDGET = 20000
DEFAULT_OTHER_TOKEN_BUDGET = 20000
_REGEX_META_RE = re.compile(r"[.*+?^$()\[\]{}|\\]")

_SCANNER_CACHE_LOCK = threading.Lock()
_GLOBAL_BASELINE_CACHE: Dict[Tuple[str, str, str, str], Tuple[Tuple[Tuple[str, int, int], ...], Dict[str, Any]]] = {}
_WORKSPACES_CACHE: Dict[Any, Tuple[Tuple[Tuple[str, int, int], ...], List[WorkspaceNode]]] = {}
_SCANNER_CACHE_GEN = 0
_MAX_SCANNER_CACHE_ENTRIES = 64


def invalidate_config_scanner_cache() -> None:
    global _SCANNER_CACHE_GEN
    with _SCANNER_CACHE_LOCK:
        _GLOBAL_BASELINE_CACHE.clear()
        _WORKSPACES_CACHE.clear()
        _SCANNER_CACHE_GEN += 1


def _stat_sig_tuple(paths: Sequence[str]) -> Tuple[Tuple[str, int, int], ...]:
    out = []
    for p in paths:
        try:
            st = os.stat(p)
            out.append((p, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            out.append((p, 0, 0))
    return tuple(out)


def _stats_still_match(expected: Tuple[Tuple[str, int, int], ...]) -> bool:
    for p, mtime_ns, size in expected:
        try:
            st = os.stat(p)
            if int(st.st_mtime_ns) != mtime_ns or int(st.st_size) != size:
                return False
        except OSError:
            if mtime_ns != 0 or size != 0:
                return False
    return True


def _extract_hook_command(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        if isinstance(cmd := (entry.get("command") or entry.get("cmd") or entry.get("script")), str) and cmd.strip():
            return cmd.strip()
        if (nested := entry.get("hooks")) is not None:
            return _extract_hook_command(nested)
    if isinstance(entry, list):
        for sub in entry:
            if (found := _extract_hook_command(sub)):
                return found
    return ""


def _ascii_hook_summary(text: str, fallback: str) -> str:
    for cand in (text, fallback, "hook"):
        if (cleaned := re.sub(r"\s+", " ", cand.encode("ascii", "ignore").decode("ascii")).strip()[:120]):
            return cleaned
    return "hook"


def scan_configured_hooks(home_dir: pathlib.Path, gemini_dir: pathlib.Path, ws_path: Optional[pathlib.Path] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()

    def _add_hook(name: str, ev_str: str, scope_label: str, cfg_path: pathlib.Path, entry: Any, matcher: str = "") -> None:
        key = (name.lower(), scope_label)
        if key in seen:
            return
        seen.add(key)
        full_cmd = _extract_hook_command(entry) or ev_str or name
        summary_src = f"{matcher}: {full_cmd}" if (matcher and matcher not in full_cmd) else full_cmd
        rec: Dict[str, Any] = {
            "name": name, "eventName": ev_str or name, "scopeLabel": scope_label,
            "filePath": str(cfg_path), "commandSummary": _ascii_hook_summary(summary_src, ev_str or name), "command": full_cmd,
        }
        if matcher:
            rec["matcher"] = matcher
        out.append(rec)

    sources: List[Tuple[pathlib.Path, str]] = [(gemini_dir / "config" / "config.json", "Global"), (home_dir / ".claude" / "settings.json", "Global")]
    if ws_path is not None:
        sources.extend([(ws_path / ".gemini" / "settings.json", "Workspace"), (ws_path / ".claude" / "settings.json", "Workspace")])
    for cfg_path, scope in sources:
        if not (raw_hooks := (safe_load_json(cfg_path) or {}).get("hooks")):
            continue
        if isinstance(raw_hooks, dict):
            for ev, val in sorted(raw_hooks.items(), key=lambda kv: str(kv[0])):
                if not (ev_s := str(ev or "").strip()) or val is None:
                    continue
                for entry in (val if isinstance(val, list) else [val]):
                    if entry:
                        cname = str(entry.get("name") or "").strip() if isinstance(entry, dict) else ""
                        matcher = str(entry.get("matcher") or "").strip() if isinstance(entry, dict) else ""
                        _add_hook(cname or ev_s, ev_s, scope, cfg_path, entry, matcher)
        elif isinstance(raw_hooks, list):
            for idx, entry in enumerate(raw_hooks):
                if not entry:
                    continue
                ev_s = str(entry.get("event") or entry.get("eventName") or "").strip() if isinstance(entry, dict) else ""
                name = str(entry.get("name") or ev_s or f"hook-{idx + 1}").strip() if isinstance(entry, dict) else f"hook-{idx + 1}"
                matcher = str(entry.get("matcher") or "").strip() if isinstance(entry, dict) else ""
                _add_hook(name, ev_s, scope, cfg_path, entry, matcher)

    g_native = home_dir / ".agents" / "hooks.json"
    native_sources: List[Tuple[pathlib.Path, str]] = [(g_native, "Global")]
    if ws_path is not None and os.path.realpath(str(ws_nh := ws_path / ".agents" / "hooks.json")) != os.path.realpath(str(g_native)):
        native_sources.append((ws_nh, "Workspace"))
    meta_keys = {"enabled", "disabled", "description", "name", "version"}
    for cfg_path, scope in native_sources:
        if not (data := safe_load_json(cfg_path)):
            continue
        for grp, gval in sorted(data.items(), key=lambda kv: str(kv[0])):
            if not (grp_s := str(grp or "").strip()) or not isinstance(gval, dict) or gval.get("enabled") is False:
                continue
            for ev, val in sorted(gval.items(), key=lambda kv: str(kv[0])):
                if not (ev_s := str(ev or "").strip()) or ev_s.lower() in meta_keys or not isinstance(val, (list, dict)):
                    continue
                for entry in (val if isinstance(val, list) else [val]):
                    if entry:
                        cname = str(entry.get("name") or "").strip() if isinstance(entry, dict) else ""
                        matcher = str(entry.get("matcher") or "").strip() if isinstance(entry, dict) else ""
                        _add_hook(cname or f"{grp_s}:{ev_s}", ev_s, scope, cfg_path, entry, matcher)
    return out


def _is_archived_path(path: pathlib.Path, archived_dir_names: Optional[Iterable[str]] = None) -> bool:
    names = frozenset(str(n).strip().lower() for n in archived_dir_names if str(n).strip()) if archived_dir_names is not None else ARCHIVED_DIR_NAMES
    return any((low := p.lower()) in names or low.startswith("_archive") for p in path.parts)


def _has_workspace_marker(path: pathlib.Path) -> bool:
    for marker in _WORKSPACE_MARKERS:
        try:
            if (path / marker).exists():
                return True
        except OSError:
            continue
    return False


def _read_git_branch(repo: pathlib.Path) -> str:
    git_entry = repo / ".git"
    try:
        head_file: Optional[pathlib.Path] = None
        if git_entry.is_dir():
            head_file = git_entry / "HEAD"
        elif git_entry.is_file() and (txt := git_entry.read_text(encoding="utf-8", errors="replace").strip()).startswith("gitdir:"):
            gd = pathlib.Path(txt.split(":", 1)[1].strip())
            head_file = (gd if gd.is_absolute() else (repo / gd).resolve()) / "HEAD"
        if head_file and head_file.is_file() and (head := head_file.read_text(encoding="utf-8", errors="replace").strip()):
            if head.startswith("ref: refs/heads/"):
                return head[16:]
            return head.split("/")[-1] if head.startswith("ref: ") else head[:8]
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return ""


def _infer_domain(wpath: pathlib.Path, code_root: pathlib.Path, domain_rules: Optional[Sequence[Tuple[str, str]]] = None, home_dir: Optional[pathlib.Path] = None) -> str:
    try:
        rel = wpath.resolve().relative_to(code_root.resolve())
        if not rel.parts:
            return "Multi-Repo Workspace Root"
        rel_low = rel.as_posix().lower()
    except (OSError, ValueError):
        rel_low = ""
    rules = domain_rules if domain_rules is not None else tuple((r["match"], r["label"]) for r in DEFAULT_SETTINGS["workspaces"]["domainRules"])
    name_low, full_low = wpath.name.lower(), str(wpath).lower()
    disp_low = display_path(wpath, home_dir).lower() if home_dir is not None else ""
    for pattern, label in rules:
        if not (pat := pattern.strip().lower()):
            continue
        if "/" in pat:
            target = disp_low if pat.startswith("~/") else (full_low if pat.startswith("/") else rel_low)
            if target and fnmatch.fnmatch(target, pat):
                return label
        elif fnmatch.fnmatch(name_low, pat) or (rel_low and fnmatch.fnmatch(rel_low, pat)):
            return label
    return "Local Workspace"


def _matches_manifest_pattern(name: str, pattern: str) -> bool:
    if not (pat := (pattern or "").strip()):
        return False
    if name == pat:
        return True
    if _REGEX_META_RE.search(pat):
        try:
            return re.fullmatch(pat, name) is not None
        except re.error:
            return False
    return False


def iter_skills_from_manifest(skills_json: pathlib.Path, base_dir: pathlib.Path, home_dir: pathlib.Path, skip_symlinks: bool = False) -> List[Tuple[str, pathlib.Path, pathlib.Path]]:
    raw_entries = (safe_load_json(skills_json) or {}).get("entries")
    if not isinstance(raw_entries, list):
        return []
    results, seen_real = [], set()
    for entry in raw_entries:
        if isinstance(entry, dict):
            raw_p, raw_inc, raw_exc = entry.get("path"), entry.get("include_only"), entry.get("exclude")
        elif isinstance(entry, str):
            raw_p, raw_inc, raw_exc = entry, None, None
        else:
            continue
        if not isinstance(raw_p, str) or not raw_p.strip():
            continue
        edir = expand_home_path(raw_p, home_dir)
        edir = edir if edir.is_absolute() else (base_dir / edir)
        inc = [str(x).strip() for x in raw_inc if isinstance(x, str) and x.strip()] if isinstance(raw_inc, list) else []
        exc = [str(x).strip() for x in raw_exc if isinstance(x, str) and x.strip()] if isinstance(raw_exc, list) else []
        try:
            children = sorted(edir.iterdir(), key=lambda x: x.name) if edir.is_dir() else []
        except OSError:
            continue
        for ch in children:
            if ch.name.startswith(".") or (skip_symlinks and ch.is_symlink()):
                continue
            if (inc and not any(_matches_manifest_pattern(ch.name, p) for p in inc)) or (exc and any(_matches_manifest_pattern(ch.name, p) for p in exc)):
                continue
            try:
                rdir = ch.resolve()
                if not (rdir / "SKILL.md").is_file() or (rkey := os.path.realpath(str(rdir))) in seen_real:
                    continue
            except OSError:
                continue
            seen_real.add(rkey)
            results.append((ch.name, ch, skills_json))
    return results


def estimate_tokens(path: pathlib.Path) -> int:
    try:
        if not path.is_file():
            return 0
        txt = path.read_text(encoding="utf-8", errors="replace")
        return max(1, len(txt) // 4) if txt.strip() else 0
    except OSError:
        return 0


def estimate_skill_preload_tokens(name: str, desc: str) -> int:
    return max(10, len(f"- **{name}**: {desc}") // 4 + 6)


def _plugin_candidate_dirs(gemini_dir: pathlib.Path, pname: str, meta: Dict[str, Any]) -> List[pathlib.Path]:
    inst = meta.get("installedFrom") if isinstance(meta.get("installedFrom"), dict) else {}
    cands = [pathlib.Path(rp).expanduser() for rp in (meta.get("path"), meta.get("installPath"), inst.get("path"), inst.get("installPath")) if isinstance(rp, str) and rp.strip()]
    for n in dict.fromkeys(x for x in (pname, str(inst.get("id") or pname).strip()) if x):
        for sub in ("config/plugins", "antigravity/plugins", "plugins", "extensions", "marketplace"):
            cands.append(gemini_dir / sub / n)
    return cands


def _compute_token_budget(rules_tokens: int, skills_tokens: int, mcp_tokens: int) -> Dict[str, Any]:
    other = skills_tokens + mcp_tokens
    total = rules_tokens + other
    tot_b = DEFAULT_RULES_TOKEN_BUDGET + DEFAULT_OTHER_TOKEN_BUDGET
    return {
        "rulesTokens": rules_tokens, "skillsTokens": skills_tokens, "mcpTokens": mcp_tokens,
        "otherTokens": other, "totalTokens": total, "rulesBudget": DEFAULT_RULES_TOKEN_BUDGET,
        "otherBudget": DEFAULT_OTHER_TOKEN_BUDGET, "totalBudget": tot_b,
        "rulesPct": round((rules_tokens / DEFAULT_RULES_TOKEN_BUDGET) * 100.0, 1),
        "otherPct": round((other / DEFAULT_OTHER_TOKEN_BUDGET) * 100.0, 1),
        "totalPct": round((total / tot_b) * 100.0, 1),
    }


def scan_global_baseline(home_dir: pathlib.Path, gemini_dir: pathlib.Path, global_agents_dir: pathlib.Path, code_root: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    cache_key = (str(home_dir), str(gemini_dir), str(global_agents_dir), str(code_root or ""))
    with _SCANNER_CACHE_LOCK:
        hit = _GLOBAL_BASELINE_CACHE.get(cache_key)
    if hit is not None and _stats_still_match(hit[0]):
        return copy.deepcopy(hit[1])

    watched = [str(gemini_dir / p) for p in ("GEMINI.md", "config/skills.json", "config/config.json", "config/mcp_config.json", "antigravity/mcp_config.json")] + [str(global_agents_dir / "skills")]
    items: List[GlobalItem] = []
    official_idx = load_official_plugins_index(gemini_dir)
    r_orig, r_lbl = resolve_rule_origin()

    gemini_md = gemini_dir / "GEMINI.md"
    try:
        has_gmd = gemini_md.is_file()
    except OSError:
        has_gmd = False
    perm_lines = line_count(gemini_md) if has_gmd else 0
    items.append({
        "id": "global-gemini-rules", "kind": "rule", "title": "Global Rules (GEMINI.md)",
        "subtitle": f"Loaded every session · {perm_lines} lines" if has_gmd else "No global rules detected",
        "subtitleMeta": {"kind": "loaded_every_session" if has_gmd else "no_global_rules", "lines": perm_lines},
        "displayPath": display_path(gemini_md, home_dir), "fullPath": str(gemini_md),
        "scope": "Auto-loaded every session to enforce global engineering guardrails" if has_gmd else "Auto-loaded every session",
        "lines": perm_lines, "tokens": estimate_tokens(gemini_md) if has_gmd else 0,
        "excerpt": read_excerpt(gemini_md, 16) if has_gmd else "~/.gemini/GEMINI.md not found",
        "fileUrl": to_file_url(gemini_md) if has_gmd else "", "origin": r_orig, "originLabel": r_lbl,
    })

    skills_json = gemini_dir / "config" / "skills.json"
    seen_sk_real, seen_sk_names = set(), set()

    def _add_skill(sk_name: str, sk_dir: pathlib.Path, plugin_name: str = "") -> None:
        try:
            sk_md = sk_dir.resolve() / "SKILL.md"
            if not sk_md.is_file():
                return
            rmd = os.path.realpath(str(sk_md))
        except OSError:
            return
        if rmd in seen_sk_real or sk_name in seen_sk_names:
            return
        seen_sk_real.add(rmd)
        seen_sk_names.add(sk_name)
        lc = line_count(sk_md)
        orig, olbl = resolve_skill_origin(sk_dir, gemini_dir, official_idx)
        if plugin_name and orig == "custom":
            orig, olbl = "official", "Official Plugin"
        sk_desc = parse_skill_desc(sk_md)
        rec: GlobalItem = {
            "id": f"global-skill-{slugify_id(sk_name)}", "kind": "skill", "title": f"Global Skill · {sk_name}",
            "subtitle": f"On-demand · {lc} lines", "subtitleMeta": {"kind": "on_demand", "lines": lc},
            "displayPath": display_path(sk_dir, home_dir), "fullPath": str(sk_md), "scope": sk_desc,
            "lines": lc, "tokens": estimate_tokens(sk_md), "preloadTokens": estimate_skill_preload_tokens(sk_name, sk_desc),
            "excerpt": read_excerpt(sk_md, 16),
            "fileUrl": to_file_url(sk_md), "origin": orig, "originLabel": olbl,
        }
        if plugin_name:
            rec["pluginName"] = plugin_name
        items.append(rec)

    for sk_slug, sk_dir, _ in iter_skills_from_manifest(skills_json, gemini_dir / "config", home_dir):
        _add_skill(sk_slug, sk_dir)
    try:
        if (fb_root := global_agents_dir / "skills").is_dir():
            for e in sorted(fb_root.iterdir(), key=lambda x: x.name):
                if not e.name.startswith("."):
                    _add_skill(e.name, e)
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    config_json = gemini_dir / "config" / "config.json"
    plugins = (safe_load_json(config_json) or {}).get("plugins")
    mcp_sources: List[Tuple[pathlib.Path, str]] = [(gemini_dir / "config" / "mcp_config.json", ""), (gemini_dir / "antigravity" / "mcp_config.json", "")]
    if isinstance(plugins, dict):
        for pname in sorted(plugins):
            meta = plugins[pname]
            if not isinstance(meta, dict) or meta.get("enabled") is False:
                continue
            inst = meta.get("installedFrom") if isinstance(meta.get("installedFrom"), dict) else {}
            ver, mkt, cat_id = str(inst.get("version") or "").strip(), str(inst.get("marketplace") or "").strip(), str(inst.get("id") or pname).strip()
            p_orig, p_lbl = resolve_plugin_origin(pname, meta)
            items.append({
                "id": f"global-plugin-{slugify_id(pname)}", "kind": "plugin", "name": pname, "title": f"Plugin · {pname}",
                "subtitle": f"Enabled plugin · v{ver}" if ver else "Enabled plugin",
                "subtitleMeta": {"kind": "enabled_plugin", "version": ver},
                "displayPath": display_path(config_json, home_dir), "fullPath": str(config_json),
                "scope": f"Source: {mkt} ({cat_id})" if mkt else f"Built-in/Local plugin ({cat_id})",
                "lines": 0, "excerpt": json.dumps({pname: meta}, ensure_ascii=False, indent=2),
                "fileUrl": to_file_url(config_json), "origin": p_orig, "originLabel": p_lbl,
            })
            for pdir in _plugin_candidate_dirs(gemini_dir, pname, meta):
                try:
                    if not pdir.is_dir():
                        continue
                except OSError:
                    continue
                watched.append(str(pdir))
                try:
                    if (ps := pdir / "skills").is_dir():
                        for e in sorted(ps.iterdir(), key=lambda x: x.name):
                            if not e.name.startswith("."):
                                _add_skill(e.name, e, plugin_name=pname)
                except OSError as exc:
                    _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
                for mf in ("mcp_config.json", ".mcp.json", "plugin.json"):
                    if (mp := pdir / mf).is_file():
                        mcp_sources.append((mp, pname))
                break

    seen_mcp: Set[str] = set()
    for mcp_path, p_owner in mcp_sources:
        servers = (safe_load_json(mcp_path) or {}).get("mcpServers")
        if not isinstance(servers, dict):
            continue
        for srv_name in sorted(servers):
            if srv_name in seen_mcp or not isinstance(srv_cfg := servers[srv_name], dict):
                continue
            seen_mcp.add(srv_name)
            cmd = str(srv_cfg.get("command") or srv_cfg.get("url") or "MCP Server")
            cmd_short = pathlib.Path(cmd).name if cmd.startswith("/") else cmd
            m_orig, m_lbl = resolve_mcp_origin(srv_name, srv_cfg, official_idx)
            mrec: GlobalItem = {
                "id": f"global-mcp-{slugify_id(srv_name)}", "kind": "mcp", "name": srv_name, "title": f"MCP · {srv_name}",
                "subtitle": f"Local tool server · {cmd_short}", "subtitleMeta": {"kind": "local_tool_server", "command": cmd_short},
                "displayPath": display_path(mcp_path, home_dir), "fullPath": str(mcp_path), "scope": f"Command: {cmd}",
                "lines": 0, "tokens": 176, "excerpt": json.dumps({srv_name: srv_cfg}, ensure_ascii=False, indent=2),
                "fileUrl": to_file_url(mcp_path), "origin": m_orig, "originLabel": m_lbl,
            }
            if p_owner:
                mrec["pluginName"] = p_owner
            items.append(mrec)

    tok_sum = lambda k: sum(int(it.get("tokens") or 0) for it in items if it.get("kind") == k)
    sk_pre_sum = sum(int(it.get("preloadTokens") or it.get("tokens") or 0) for it in items if it.get("kind") == "skill")
    result = {"permanentLines": perm_lines, "items": items, "tokenBudget": _compute_token_budget(tok_sum("rule"), sk_pre_sum, tok_sum("mcp"))}
    for it in items:
        if (fp := str(it.get("fullPath") or "")):
            watched.extend([fp, str(pathlib.Path(fp).parent)])
    if (sjd := safe_load_json(skills_json)) and isinstance(sjd.get("entries"), list):
        for entry in sjd["entries"]:
            raw_p = entry.get("path") if isinstance(entry, dict) else (entry if isinstance(entry, str) else None)
            if isinstance(raw_p, str) and raw_p.strip():
                ep = expand_home_path(raw_p, home_dir)
                watched.append(str(ep if ep.is_absolute() else (gemini_dir / "config" / ep)))
    sig = _stat_sig_tuple(list(dict.fromkeys(watched)))
    with _SCANNER_CACHE_LOCK:
        if len(_GLOBAL_BASELINE_CACHE) >= _MAX_SCANNER_CACHE_ENTRIES:
            _GLOBAL_BASELINE_CACHE.clear()
        _GLOBAL_BASELINE_CACHE[cache_key] = (sig, copy.deepcopy(result))
    return result


def _scan_workspace_mounts(wpath: pathlib.Path, rel_path: str, home_dir: pathlib.Path, gemini_dir: pathlib.Path, official_idx: Optional[Dict[str, Set[str]]] = None) -> List[MountItem]:
    mounts: List[MountItem] = []
    seen_rules, seen_sk_real, seen_sk_names = set(), set(), set()
    r_orig, r_lbl = resolve_rule_origin()

    def _add_rule(fp: pathlib.Path, short: str, disp: str, desc: str) -> None:
        try:
            if not fp.is_file() or (real := os.path.realpath(str(fp))) in seen_rules:
                return
            seen_rules.add(real)
        except OSError:
            return
        mounts.append({
            "id": f"mount-rule-{slugify_id(rel_path + '-' + short)}", "shortName": short, "kind": "rule", "kindLabel": "Workspace Rule",
            "lines": line_count(fp), "tokens": estimate_tokens(fp), "displayPath": disp, "fullPath": str(fp),
            "description": desc, "excerpt": read_excerpt(fp, 16), "fileUrl": to_file_url(fp), "origin": r_orig, "originLabel": r_lbl,
        })

    for fn, desc in (("AGENTS.md", "Workspace engineering and collaboration rules auto-loaded on entry"), ("GEMINI.md", "Workspace Gemini instructions auto-loaded on entry")):
        _add_rule(wpath / fn, fn, f"{rel_path}/{fn}" if rel_path else fn, desc)
    try:
        if (rdir := wpath / ".agents" / "rules").is_dir():
            for rf in sorted(rdir.iterdir(), key=lambda x: x.name):
                if not rf.name.startswith(".") and rf.suffix.lower() == ".md":
                    _add_rule(rf, rf.name, f"{rel_path}/.agents/rules/{rf.name}", "Scoped workspace rule under .agents/rules/")
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)

    def _add_ws_skill(name: str, sk_dir: pathlib.Path, disp: str) -> None:
        try:
            sk_md = sk_dir.resolve() / "SKILL.md"
            if not sk_md.is_file() or (rmd := os.path.realpath(str(sk_md))) in seen_sk_real or name in seen_sk_names:
                return
            seen_sk_real.add(rmd)
            seen_sk_names.add(name)
        except OSError:
            return
        orig, olbl = resolve_skill_origin(sk_dir, gemini_dir, official_idx)
        sk_desc = parse_skill_desc(sk_md)
        mounts.append({
            "id": f"mount-skill-{slugify_id(rel_path + '-' + name)}", "shortName": name, "kind": "skill", "kindLabel": "Workspace Skill",
            "lines": line_count(sk_md), "tokens": estimate_tokens(sk_md), "preloadTokens": estimate_skill_preload_tokens(name, sk_desc),
            "displayPath": disp, "fullPath": str(sk_md),
            "description": sk_desc, "excerpt": read_excerpt(sk_md, 16), "fileUrl": to_file_url(sk_md), "origin": orig, "originLabel": olbl,
        })

    for slug, sdir, _ in iter_skills_from_manifest(wpath / ".agents" / "skills.json", wpath / ".agents", home_dir):
        _add_ws_skill(slug, sdir, f"{rel_path}/.agents/skills.json ({slug})")
    try:
        if (sdir := wpath / ".agents" / "skills").is_dir():
            for sk in sorted(sdir.iterdir(), key=lambda x: x.name):
                if not sk.name.startswith("."):
                    _add_ws_skill(sk.name, sk, f"{rel_path}/.agents/skills/{sk.name}")
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    return mounts


def discover_projects(gemini_dir: pathlib.Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    pdir = gemini_dir / "config" / "projects"
    try:
        pfiles = sorted(pdir.glob("*.json"), key=lambda x: x.name) if pdir.is_dir() else []
    except OSError:
        return out
    for pf in pfiles:
        data = safe_load_json(pf)
        resources = (data.get("projectResources") or {}).get("resources") if isinstance(data, dict) and isinstance(data.get("projectResources"), dict) else None
        if not isinstance(resources, list):
            continue
        pname = str(data.get("name") or pf.stem).strip()  # type: ignore[union-attr]
        folders, labels = [], []
        for res in resources:
            if not isinstance(res, dict):
                continue
            uri = res.get("folderUri") or (res["gitFolder"].get("folderUri") if isinstance(res.get("gitFolder"), dict) else None)
            if isinstance(uri, str) and (p := uri_to_path(uri)) is not None and str(p) not in folders:
                folders.append(str(p))
                labels.append(p.name or str(p))
        if folders:
            out.append({"id": slugify_id(pname, fallback="project"), "name": pname, "folders": folders, "folderLabels": labels})
    return out


def _expand_scan_pattern(pattern: str, archived_dir_names: Iterable[str]) -> List[pathlib.Path]:
    parts = pathlib.Path(pattern).parts
    if not parts:
        return []
    current = [pathlib.Path(parts[0])]
    for seg in parts[1:]:
        nxt: List[pathlib.Path] = []
        is_glob = any(ch in seg for ch in ("*", "?", "["))
        for base in current:
            if is_glob:
                try:
                    children = sorted(base.iterdir(), key=lambda x: x.name) if base.is_dir() else []
                except OSError:
                    continue
                for ch in children:
                    if not ch.name.startswith(".") and not _is_archived_path(ch, archived_dir_names) and fnmatch.fnmatch(ch.name, seg):
                        try:
                            if ch.is_dir():
                                nxt.append(ch)
                        except OSError:
                            continue
            else:
                cand = base / seg
                if not _is_archived_path(cand, archived_dir_names):
                    try:
                        if cand.is_dir():
                            nxt.append(cand)
                    except OSError:
                        continue
        current = nxt
        if not current:
            break
    return current


def _discover_code_root_dirs(code_root: pathlib.Path, settings: Optional[LensSettings] = None) -> List[pathlib.Path]:
    cfg = settings or load_settings(home_dir=code_root.parent, cli_overrides={"code_root": code_root})
    pats = list(dict.fromkeys((p.rstrip("/") if p != "/" else "/") for p in cfg.resolved_scan_dirs(code_root=code_root) if p))
    ordered = sorted(enumerate(pats), key=lambda it: (len(pathlib.Path(it[1]).parts), it[0]))
    cands, accepted = [], set()
    for _, pat in ordered:
        has_deeper = any(o != pat and o.startswith(pat + "/") for o in pats)
        for d in _expand_scan_pattern(pat, cfg.archived_dir_names):
            try:
                rd = os.path.realpath(str(d))
            except OSError:
                continue
            if rd in accepted or any(rd.startswith(a.rstrip(os.sep) + os.sep) for a in accepted) or (has_deeper and not _has_workspace_marker(d)):
                continue
            accepted.add(rd)
            cands.append(d)
    return cands


def scan_workspaces(home_dir: pathlib.Path, code_root: pathlib.Path, gemini_dir: pathlib.Path, settings: Optional[LensSettings] = None, extra_paths: Optional[Sequence[pathlib.Path]] = None) -> List[WorkspaceNode]:
    cfg = settings or load_settings(home_dir=home_dir, cli_overrides={"code_root": code_root})
    extra_key = tuple(str(pathlib.Path(ep).expanduser()) for ep in (extra_paths or ()) if ep is not None)
    scan_dirs_key = tuple(cfg.resolved_scan_dirs(code_root=code_root))
    cache_key = (str(home_dir), str(code_root), str(gemini_dir), extra_key, scan_dirs_key, tuple(sorted(cfg.archived_dir_names)), tuple(cfg.domain_rules))
    with _SCANNER_CACHE_LOCK:
        ws_hit = _WORKSPACES_CACHE.get(cache_key)
    if ws_hit is not None and _stats_still_match(ws_hit[0]):
        return [{**ws, "mounts": [dict(m) for m in ws["mounts"]]} for ws in ws_hit[1]]

    projects = discover_projects(gemini_dir)
    proj_by_real: Dict[str, Dict[str, Any]] = {}
    for proj in projects:
        for f_str in proj.get("folders") or []:
            try:
                proj_by_real[os.path.realpath(f_str)] = proj
            except OSError:
                proj_by_real[f_str] = proj

    candidates: List[Tuple[pathlib.Path, bool]] = [
        *((p, False) for p in _discover_code_root_dirs(code_root, settings=cfg)),
        *((pathlib.Path(f), False) for proj in projects for f in (proj.get("folders") or [])),
        *((pathlib.Path(ep).expanduser(), True) for ep in (extra_paths or ()) if ep is not None),
    ]
    official_idx = load_official_plugins_index(gemini_dir)
    seen_real, used_ids, workspaces = set(), set(), []
    for wpath, is_explicit in candidates:
        try:
            if not wpath.is_dir() or ((not is_explicit) and _is_archived_path(wpath, cfg.archived_dir_names)):
                continue
            real = os.path.realpath(str(wpath))
        except OSError:
            continue
        if real in seen_real:
            continue
        seen_real.add(real)
        try:
            rel_obj = pathlib.Path(real).relative_to(code_root.resolve())
            rel_path = rel_obj.as_posix() if rel_obj.parts else wpath.name
        except (OSError, ValueError):
            rel_path = display_path(wpath, home_dir)
        base_id = slugify_id(wpath.name, fallback="workspace")
        wid, sfx = base_id, 2
        while wid in used_ids:
            wid, sfx = f"{base_id}-{sfx}", sfx + 1
        used_ids.add(wid)

        mounts = _scan_workspace_mounts(wpath, rel_path, home_dir, gemini_dir, official_idx)
        ws_node: WorkspaceNode = {
            "id": wid, "label": wpath.name, "relPath": rel_path, "fullPath": str(wpath),
            "domain": _infer_domain(wpath, code_root, domain_rules=cfg.domain_rules, home_dir=home_dir),
            "branch": _read_git_branch(wpath), "mountedCount": len(mounts), "sessionCount": 0, "runningSessionCount": 0,
            "summary": f"{len(mounts)} mounted" if mounts else "No dedicated rules or skills", "mounts": mounts,
            "tokenBudget": _compute_token_budget(sum(int(m.get("tokens") or 0) for m in mounts if m.get("kind") == "rule"), sum(int(m.get("preloadTokens") or m.get("tokens") or 0) for m in mounts if m.get("kind") == "skill"), 0),
        }
        if (pm := proj_by_real.get(real)) is not None:
            ws_node["projectName"], ws_node["projectFolders"] = str(pm.get("name") or ""), list(pm.get("folderLabels") or [])
        workspaces.append(ws_node)

    workspaces.sort(key=lambda ws: (1 if pathlib.Path(ws["fullPath"]).resolve() == code_root.resolve() else 0, 0 if ws["mountedCount"] > 0 else 1, ws["label"].lower()))

    watched = [str(code_root), str(gemini_dir / "config" / "projects"), *extra_key]
    try:
        if (pdir := gemini_dir / "config" / "projects").is_dir():
            watched.extend(str(pf) for pf in sorted(pdir.glob("*.json"), key=lambda x: x.name))
    except OSError as exc:
        _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    for pat in scan_dirs_key:
        pre = []
        for part in pathlib.Path(pat).parts:
            if any(ch in part for ch in ("*", "?", "[")):
                break
            pre.append(part)
        if pre:
            watched.append(str(pathlib.Path(*pre)))
    for ws in workspaces:
        wp = pathlib.Path(ws["fullPath"])
        watched.extend([str(wp.parent), str(wp), *(str(wp / s) for s in ("AGENTS.md", "GEMINI.md", ".agents", ".agents/rules", ".agents/skills", ".agents/skills.json", ".git", ".git/HEAD"))])
        watched.extend(str(m["fullPath"]) for m in ws.get("mounts", []) if m.get("fullPath"))

    ws_sig = _stat_sig_tuple(list(dict.fromkeys(watched)))
    with _SCANNER_CACHE_LOCK:
        if len(_WORKSPACES_CACHE) >= _MAX_SCANNER_CACHE_ENTRIES:
            _WORKSPACES_CACHE.clear()
        _WORKSPACES_CACHE[cache_key] = (ws_sig, [{**ws, "mounts": [dict(m) for m in ws["mounts"]]} for ws in workspaces])
    return workspaces


def build_skill_lookup(global_items: Iterable[GlobalItem], workspaces: Iterable[WorkspaceNode]) -> Dict[str, Dict[str, Any]]:
    lookup: Dict[str, Dict[str, Any]] = {}
    def _reg(fp: str, entry: Dict[str, Any]) -> None:
        if fp:
            lookup[fp] = entry
            try:
                lookup[os.path.realpath(fp)] = entry
            except OSError as exc:
                _LOG.debug("Ignored %s: %s", type(exc).__name__, exc)
    for gi in global_items:
        if gi.get("kind") != "skill":
            continue
        fp = gi.get("fullPath") or ""
        is_pl = bool(gi.get("pluginName")) or ("/plugins/" in fp.lower())
        name = gi["title"].replace("Global Skill · ", "").replace("Plugin Skill · ", "").replace("全局技能 · ", "").strip()
        _reg(fp, {"id": gi["id"], "name": name, "scope": "plugin" if is_pl else "global", "scopeLabel": "Plugin Skill" if is_pl else "Global Skill", "origin": gi.get("origin") or "custom", "originLabel": gi.get("originLabel") or "Custom", "path": fp, "excerpt": gi["excerpt"], "fileUrl": gi["fileUrl"]})
    for ws in workspaces:
        for m in ws.get("mounts", []):
            if m.get("kind") == "skill":
                _reg(m.get("fullPath") or "", {"id": m["id"], "name": m["shortName"], "scope": "workspace", "scopeLabel": "Workspace Skill", "origin": m.get("origin") or "custom", "originLabel": m.get("originLabel") or "Custom", "workspaceId": ws["id"], "path": m.get("fullPath") or "", "excerpt": m["excerpt"], "fileUrl": m["fileUrl"]})
    return lookup


def scan_local_config(home_dir: Optional[pathlib.Path] = None, code_root: Optional[pathlib.Path] = None, global_agents_dir: Optional[pathlib.Path] = None, gemini_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    home = (home_dir or pathlib.Path.home()).expanduser()
    cfg = load_settings(home_dir=home, cli_overrides={"code_root": code_root} if code_root is not None else None)
    gagents, gdir = (global_agents_dir or (home / ".agents")).expanduser(), (gemini_dir or (home / ".gemini")).expanduser()
    return {
        "globalBaseline": scan_global_baseline(home_dir=home, gemini_dir=gdir, global_agents_dir=gagents, code_root=cfg.code_root),
        "workspaces": scan_workspaces(home_dir=home, code_root=cfg.code_root, gemini_dir=gdir, settings=cfg),
    }
