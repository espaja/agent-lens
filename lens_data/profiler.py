"""Deterministic read-only local Antigravity session & context-tax profiler."""

from __future__ import annotations

import logging
import math
import os
import pathlib
import pwd
import re
import time
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .errors import LensApiError
from .runtime_paths import resolve_repo_root
from .config_scanner import estimate_tokens, scan_global_baseline, scan_workspaces
from .schema import WorkspaceNode, display_path, now_scanned_at, scrub_sensitive_text, slugify_id, ts_to_iso, uri_to_path
from .session_store import (
    MAX_CHILD_TRANSCRIPTS_TO_SCAN,
    SessionStore,
    _classify_command_diagnostic,
    _dir_prefix_variants,
    _fast_stat_sig,
    _group_root_children,
    _is_ephemeral_tmp_write,
    _match_all_workspaces,
    _normalize_modified_rel_path,
    _precompute_ws_entries,
    classify_session_row,
    collect_edited_path_variants,
    collect_manifest_skill_entrypoints,
    discover_local_skill_root_entries,
    is_bare_skill_source_read,
    parse_transcript_file,
)
from .settings import load_settings

_LOG = logging.getLogger(__name__)
PROFILER_SCHEMA_VERSION = 1
DEFAULT_PROFILE_DAYS = 14.0
DEFAULT_PROFILE_LIMIT = 100
DEFAULT_MIN_ZOMBIE_SESSIONS = 5


def _resolve_default_home(explicit_home: Optional[pathlib.Path] = None) -> pathlib.Path:
    if explicit_home is not None:
        return pathlib.Path(explicit_home).expanduser()
    env_home = pathlib.Path.home().expanduser()
    try:
        if os.access(str(env_home / ".gemini"), os.R_OK) and any(
            (env_home / ".gemini" / sub).is_dir() for sub in ("antigravity", "antigravity-cli", "antigravity-ide")
        ):
            return env_home
    except OSError as exc:
        _LOG.debug("Env home check failed: %s", exc)
    try:
        pw_dir = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).expanduser()
        if pw_dir != env_home and os.access(str(pw_dir / ".gemini"), os.R_OK):
            return pw_dir
    except (KeyError, OSError) as exc:
        _LOG.debug("Passwd home fallback skipped: %s", exc)
    return env_home


def split_skill_tokens(path: pathlib.Path) -> Tuple[int, int]:
    """Split a SKILL.md into (always_on_catalog_preload_tokens, on_demand_body_tokens)."""
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError:
        return 0, 0
    if not raw_text.strip():
        return 0, 0
    lines = raw_text.splitlines()
    if lines and lines[0].strip() == "---":
        end_idx = next((i for i in range(1, min(len(lines), 120)) if lines[i].strip() == "---"), None)
        if end_idx is not None:
            fm_lines = lines[1:end_idx]
            name_val, desc_parts, idx = path.parent.name, [], 0
            while idx < len(fm_lines):
                ln = fm_lines[idx]
                if m_name := re.match(r"^name:\s*(.+)$", ln):
                    if cleaned_n := m_name.group(1).strip().strip("'\""):
                        name_val = cleaned_n
                    idx += 1
                    continue
                if m_desc := re.match(r"^description:\s*(.*)$", ln):
                    val = m_desc.group(1).strip()
                    if val in (">-", ">", "|-", "|", ""):
                        idx += 1
                        while idx < len(fm_lines):
                            sub = fm_lines[idx]
                            if sub and not sub[0].isspace():
                                break
                            if sub.strip():
                                desc_parts.append(sub.strip())
                            idx += 1
                        continue
                    if cleaned_d := val.strip("'\""):
                        desc_parts.append(cleaned_d)
                idx += 1
            preload_tok = max(16, ((len(name_val) + len(" ".join(desc_parts).strip())) // 4) + 12)
            body_text = "\n".join(lines[end_idx + 1 :]).strip()
            return preload_tok, (max(1, len(body_text) // 4) if body_text else 0)
    total_tok = estimate_tokens(path)
    preload_fb = min(80, total_tok)
    return preload_fb, max(0, total_tok - preload_fb)


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 1)
    pos = max(0.0, min(1.0, q)) * (len(ordered) - 1)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo), 1) if lo != hi else round(ordered[lo], 1)


def _norm_realpath_str(raw: pathlib.Path) -> str:
    try:
        return os.path.realpath(str(raw)).rstrip(os.sep)
    except OSError:
        return str(raw).rstrip(os.sep)


def _resolve_target_dir(repo_path: Optional[pathlib.Path]) -> pathlib.Path:
    cand = pathlib.Path(repo_path).expanduser() if repo_path is not None else pathlib.Path.cwd()
    try:
        return resolve_repo_root(cand)
    except LensApiError:
        return pathlib.Path(_norm_realpath_str(cand))


def _format_source_hint(disp_path: str, plugin_name: str = "") -> str:
    if plugin_name:
        return f"plugin '{plugin_name}' (~/.gemini/config/config.json) · {disp_path}"
    return disp_path


def profile_sessions(
    *,
    repo_path: Optional[pathlib.Path] = None,
    all_workspaces: bool = False,
    days: float = DEFAULT_PROFILE_DAYS,
    limit: int = DEFAULT_PROFILE_LIMIT,
    include_bounties: bool = False,
    min_sessions_for_zombie: int = DEFAULT_MIN_ZOMBIE_SESSIONS,
    home_dir: Optional[pathlib.Path] = None,
    code_root: Optional[pathlib.Path] = None,
    global_agents_dir: Optional[pathlib.Path] = None,
    gemini_dir: Optional[pathlib.Path] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    eff_home = _resolve_default_home(home_dir)
    cfg = load_settings(home_dir=eff_home, cli_overrides={"code_root": code_root} if code_root is not None else None)
    eff_code_root = cfg.code_root
    eff_agents_dir = (global_agents_dir or (eff_home / ".agents")).expanduser()
    eff_gemini_dir = (gemini_dir or (eff_home / ".gemini")).expanduser()
    eff_now = float(now_ts) if now_ts is not None else time.time()
    eff_limit, eff_min_zombie = max(1, int(limit)), max(1, int(min_sessions_for_zombie))

    target_dir = None if all_workspaces else _resolve_target_dir(repo_path)
    target_real = _norm_realpath_str(target_dir) if target_dir is not None else ""

    gb = scan_global_baseline(eff_home, eff_gemini_dir, eff_agents_dir, eff_code_root)
    workspaces = scan_workspaces(eff_home, eff_code_root, eff_gemini_dir, settings=cfg, extra_paths=[target_dir] if target_dir is not None else None)
    target_ws: Optional[WorkspaceNode] = (
        next((ws for ws in workspaces if _norm_realpath_str(pathlib.Path(ws["fullPath"])) == target_real), None)
        if target_dir is not None
        else None
    )

    rule_mounts: List[Dict[str, Any]] = []
    skill_mounts: Dict[str, Dict[str, Any]] = {}
    duplicate_mounts: List[Dict[str, Any]] = []
    mcp_mounts: Dict[str, Dict[str, Any]] = {}
    global_skill_by_slug: Dict[str, Dict[str, Any]] = {}

    for gi in gb.get("items") or ():
        kind, fp_str = str(gi.get("kind") or ""), str(gi.get("fullPath") or "")
        fp_obj = pathlib.Path(fp_str) if fp_str else None
        disp_p = display_path(fp_obj, eff_home) if fp_obj else fp_str
        plug_n = str(gi.get("pluginName") or "").strip()
        if kind == "rule" and int(gi.get("lines") or 0) > 0:
            rule_mounts.append({
                "name": "GEMINI.md", "scope": "global", "lines": int(gi.get("lines") or 0),
                "preloadTokens": int(gi.get("tokens") or (estimate_tokens(fp_obj) if fp_obj else 0)),
                "path": disp_p or "~/.gemini/GEMINI.md",
            })
        elif kind == "skill":
            raw_name = str(gi.get("title") or "").replace("Global Skill · ", "").replace("Plugin Skill · ", "").replace("全局技能 · ", "").strip()
            if not raw_name:
                continue
            sk_key = slugify_id(raw_name, fallback=raw_name.lower())
            pre_tok, body_tok = split_skill_tokens(fp_obj) if fp_obj else (40, int(gi.get("tokens") or 0))
            scope_s = "plugin" if (plug_n or "/plugins/" in fp_str.lower()) else "global"
            entry = {
                "key": sk_key, "name": raw_name, "kind": "skill", "scope": scope_s, "pluginName": plug_n,
                "preloadTokens": pre_tok, "bodyTokens": body_tok, "lines": int(gi.get("lines") or 0),
                "path": disp_p, "sourceHint": _format_source_hint(disp_p, plug_n),
            }
            skill_mounts[sk_key] = global_skill_by_slug[sk_key] = entry
        elif kind == "mcp":
            srv_name = str(gi.get("name") or str(gi.get("title") or "").replace("MCP · ", "")).strip()
            if not srv_name:
                continue
            m_key = slugify_id(srv_name, fallback=srv_name.lower())
            mcp_mounts[m_key] = {
                "key": m_key, "name": srv_name, "kind": "mcp", "scope": "plugin" if plug_n else "global",
                "pluginName": plug_n, "preloadTokens": int(gi.get("tokens") or 176), "bodyTokens": 0, "lines": 0,
                "path": disp_p, "sourceHint": _format_source_hint(disp_p, plug_n),
            }

    for ws in (workspaces if all_workspaces else ([target_ws] if target_ws is not None else ())):
        ws_lbl = str(ws.get("label") or ws.get("id") or "workspace")
        for m in ws.get("mounts") or ():
            mk, mfp_str, short_n = str(m.get("kind") or ""), str(m.get("fullPath") or ""), str(m.get("shortName") or "").strip()
            if not short_n:
                continue
            mfp = pathlib.Path(mfp_str) if mfp_str else None
            disp_m = display_path(mfp, eff_home) if mfp else mfp_str
            if mk == "rule" and not all_workspaces:
                rule_mounts.append({"name": short_n, "scope": "workspace", "workspace": ws_lbl, "lines": int(m.get("lines") or 0), "preloadTokens": int(m.get("tokens") or (estimate_tokens(mfp) if mfp else 0)), "path": disp_m})
            elif mk == "skill":
                sk_key = slugify_id(short_n, fallback=short_n.lower())
                pre_tok, body_tok = split_skill_tokens(mfp) if mfp else (40, int(m.get("tokens") or 0))
                if sk_key in global_skill_by_slug:
                    duplicate_mounts.append({"key": sk_key, "name": short_n, "workspace": ws_lbl, "globalPath": global_skill_by_slug[sk_key]["path"], "workspacePath": disp_m, "duplicatePreloadTokens": pre_tok})
                if not all_workspaces:
                    dup_extra = global_skill_by_slug[sk_key]["preloadTokens"] if sk_key in global_skill_by_slug else 0
                    skill_mounts[sk_key] = {
                        "key": sk_key, "name": short_n, "kind": "skill",
                        "scope": "workspace+global" if sk_key in global_skill_by_slug else "workspace",
                        "pluginName": "", "workspace": ws_lbl, "preloadTokens": pre_tok + dup_extra,
                        "bodyTokens": body_tok, "lines": int(m.get("lines") or 0), "path": disp_m, "sourceHint": disp_m,
                    }

    known_skill_aliases = {alias: k for k, ent in skill_mounts.items() for alias in (k, str(ent["name"]).strip().lower())}
    mcp_aliases = {alias: k for k, ent in mcp_mounts.items() for alias in (k, str(ent["name"]).strip().lower(), str(ent["name"]).strip().lower().replace("-", "_"))}

    store = SessionStore(home_dir=eff_home, code_root=eff_code_root, global_agents_dir=eff_agents_dir, gemini_dir=eff_gemini_dir)
    broots = store._discover_brain_roots()
    db_connected, rows_by_id = store._query_db_rows()
    rows_by_id.update(store._scan_fs_brain_rows(set(rows_by_id), broots))
    root_ids, children_by_root = _group_root_children(rows_by_id)
    ws_entries = _precompute_ws_entries(workspaces)
    local_sk_roots = discover_local_skill_root_entries(eff_home, eff_agents_dir, workspaces, gemini_dir=eff_gemini_dir, settings=cfg)
    store_prefs = _dir_prefix_variants(cfg.store_dir, eff_home)
    gem_prefs = _dir_prefix_variants(eff_gemini_dir, eff_home)
    global_manifest_eps = collect_manifest_skill_entrypoints(eff_home, eff_gemini_dir, cfg.store_dir, global_agents_dir=eff_agents_dir)

    cutoff_ts = (eff_now - float(days) * 86400.0) if days > 0 else 0.0
    candidates: List[Tuple[float, str, Dict[str, Any], List[Dict[str, Any]], str]] = []
    for rid in root_ids:
        row = rows_by_id[rid]
        skind, _ = classify_session_row(row)
        if skind == "probe" or (skind == "bounty_exec" and not include_bounties):
            continue
        children = sorted(children_by_root.get(rid, []), key=lambda c: (c["mtime"], c["agent_name"]))
        eff_m = max([float(row.get("mtime") or 0.0), *(float(c.get("mtime") or 0.0) for c in children)])
        if cutoff_ts > 0 and eff_m > 0 and eff_m < cutoff_ts:
            continue
        candidates.append((eff_m, rid, row, children, skind))
    candidates.sort(key=lambda it: it[0], reverse=True)

    matched_sessions = human_sessions = bounty_sessions = total_turns = 0
    tot_in_tok = tot_cache_tok = tot_out_tok = 0
    upstream_retries = upstream_retry_sessions = 0
    human_wait_pauses = 0
    human_wait_sec = 0.0
    turn_durations: List[float] = []
    turn_tool_counts: List[float] = []
    heavy_turns: List[Dict[str, Any]] = []
    spin_loops: List[Dict[str, Any]] = []
    fail_sig_agg: Dict[Tuple[str, str], Dict[str, Any]] = {}
    file_churn_agg: Dict[str, Dict[str, Any]] = {}
    skill_hit_sessions: Counter[str] = Counter()
    skill_hit_calls: Counter[str] = Counter()
    mcp_hit_sessions: Counter[str] = Counter()
    mcp_hit_calls: Counter[str] = Counter()
    multi_agent_sessions = total_children = error_children = zero_write_children = unrecycled_workers = 0

    for _eff_m, rid, row, children, skind in candidates:
        if matched_sessions >= eff_limit:
            break
        sdir = store._find_brain_dir(rid, str(row.get("source_app") or ""))
        tp = (sdir / ".system_generated" / "logs" / "transcript.jsonl") if sdir else None
        parsed = parse_transcript_file(tp, is_child=False) if (tp is not None and _fast_stat_sig(tp) != (0, 0)) else None

        matched_ws_list, _, _ = _match_all_workspaces(row.get("workspace_uris") or [], workspaces, _ws_entries=ws_entries)
        if not matched_ws_list and parsed is not None:
            if hints := list(dict.fromkeys([*(parsed.get("workspaceHints") or []), *(parsed.get("toolPathHints") or [])])):
                matched_ws_list, _, _ = _match_all_workspaces(hints, workspaces, _ws_entries=ws_entries)

        if not all_workspaces and target_dir is not None:
            ws_match = any((target_ws is not None and ws["id"] == target_ws["id"]) or _norm_realpath_str(pathlib.Path(ws["fullPath"])) == target_real for ws in matched_ws_list)
            if not ws_match and target_real:
                for raw_u in [*(row.get("workspace_uris") or ()), *((parsed.get("workspaceHints") or ()) if parsed else ())]:
                    if (up := uri_to_path(str(raw_u))) is not None:
                        ur = _norm_realpath_str(up)
                        if ur == target_real or ur.startswith(target_real + os.sep):
                            ws_match = True
                            break
            if not ws_match:
                continue

        matched_sessions += 1
        bounty_sessions += 1 if skind == "bounty_exec" else 0
        human_sessions += 0 if skind == "bounty_exec" else 1
        eff_ws = target_ws or (matched_ws_list[0] if matched_ws_list else None)
        sess_title = scrub_sensitive_text(str(row.get("title") or (parsed.get("firstUserInput") if parsed else "") or f"Session {rid[:8]}").strip())[:80]

        child_parsed_list: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        for ch in children[:MAX_CHILD_TRANSCRIPTS_TO_SCAN]:
            cid = str(ch.get("conversation_id") or "")
            if cid and (cdir := store._find_brain_dir(cid, str(ch.get("source_app") or ""))):
                ctp = cdir / ".system_generated" / "logs" / "transcript.jsonl"
                if _fast_stat_sig(ctp) != (0, 0):
                    child_parsed_list.append((ch, parse_transcript_file(ctp, actor_handle=f"@{ch.get('agent_name') or cid[:8]}", is_child=True)))

        if children or (parsed and (parsed.get("hasSwarmTool") or parsed.get("subagents"))):
            multi_agent_sessions += 1
            total_children += len(children)
            unrecycled_workers += sum(1 for ch in children if not ch.get("killed") and "RUNNING" not in str(ch.get("status") or "").upper() and ch.get("is_swarm_worker"))
            for _ch_meta, cp in child_parsed_list:
                if not (cp.get("writeStats") or {}):
                    zero_write_children += 1
                if any(
                    str(ev.get("kind") or "") in ("command_fail", "error")
                    and _classify_command_diagnostic(str(ev.get("cmd") or ""), str(ev.get("stderrExcerpt") or ev.get("summary") or ""), ev.get("exitCode") if isinstance(ev.get("exitCode"), int) else None, str(ev.get("tool") or "")) != "benign"
                    for ev in (cp.get("cmdEvents") or ())
                ):
                    error_children += 1

        sess_sk_hits: Counter[str] = Counter()
        sess_mcp_hits: Counter[str] = Counter()
        sess_writes: Dict[str, Dict[str, int]] = {}
        sess_cmds: List[Mapping[str, Any]] = []
        sess_up_retries = 0
        sess_objs = [*([parsed] if parsed is not None else []), *(cp for _, cp in child_parsed_list)]
        sess_ws_for_sk = matched_ws_list if matched_ws_list else ([eff_ws] if eff_ws is not None else [])
        sess_ws_prefs = [pf for w in sess_ws_for_sk if w.get("fullPath") for pf in _dir_prefix_variants(pathlib.Path(str(w["fullPath"])), eff_home)]
        sess_manifest_eps = (
            global_manifest_eps | collect_manifest_skill_entrypoints(eff_home, eff_gemini_dir, cfg.store_dir, sess_ws_for_sk, global_agents_dir=eff_agents_dir)
            if sess_ws_for_sk
            else global_manifest_eps
        )
        sess_edited = collect_edited_path_variants(sess_objs, eff_home) if local_sk_roots else set()

        for p_obj in sess_objs:
            tot_in_tok += int(p_obj.get("inputTokens") or 0)
            tot_cache_tok += int(p_obj.get("cacheReadTokens") or 0)
            tot_out_tok += int(p_obj.get("outputTokens") or 0)
            sess_up_retries += int(p_obj.get("upstreamRetries") or 0)
            sess_cmds.extend(p_obj.get("cmdEvents") or ())

            for sr in p_obj.get("skillReads") or ():
                if str(sr.get("prefix") or "") == "system":
                    continue
                if is_bare_skill_source_read(
                    sr,
                    local_skill_roots=local_sk_roots,
                    manifest_entrypoints=sess_manifest_eps,
                    session_ws_prefixes=sess_ws_prefs,
                    edited_paths=sess_edited,
                    home_dir=eff_home,
                    store_prefixes=store_prefs,
                    gemini_prefixes=gem_prefs,
                ):
                    continue
                raw_slug = str(sr.get("slug") or "").strip().lower() or (pathlib.Path(str(sr["path"]).replace("\\", "/")).parent.name.lower() if sr.get("path") else "")
                if canon_sk := (known_skill_aliases.get(raw_slug) or known_skill_aliases.get(slugify_id(raw_slug, fallback="")) or slugify_id(raw_slug, fallback="")):
                    sess_sk_hits[canon_sk] += 1

            seen_pm: Set[str] = set()
            for pm_tok, _pm_ts in p_obj.get("promptMentions") or ():
                pm_low = str(pm_tok or "").strip().lower()
                canon_pm = known_skill_aliases.get(pm_low) or known_skill_aliases.get(slugify_id(pm_low, fallback=""))
                if canon_pm and canon_pm not in seen_pm:
                    seen_pm.add(canon_pm)
                    if sess_sk_hits[canon_pm] == 0:
                        sess_sk_hits[canon_pm] += 1

            for srv, cnt in (p_obj.get("mcpCallCounts") or {}).items():
                s_low = str(srv or "").strip().lower()
                canon_m = mcp_aliases.get(s_low) or mcp_aliases.get(slugify_id(s_low, fallback="")) or slugify_id(s_low, fallback="")
                if canon_m and int(cnt) > 0:
                    sess_mcp_hits[canon_m] += int(cnt)

            for pref_k, cnt in (p_obj.get("toolPrefixes") or {}).items():
                p_low = str(pref_k or "").strip().lower()
                if (canon_m := (mcp_aliases.get(p_low) or mcp_aliases.get(slugify_id(p_low, fallback="")))) and int(cnt) > 0:
                    sess_mcp_hits[canon_m] += int(cnt)

            for wp, wrec in (p_obj.get("writeStats") or {}).items():
                if not wp or _is_ephemeral_tmp_write(wp, eff_ws):
                    continue
                rel = _normalize_modified_rel_path(wp, eff_ws, eff_home).replace("\\", "/")
                if not rel or rel == ".tmp" or rel.startswith((".tmp/", "tmp/")) or "/scratch/" in wp.replace("\\", "/"):
                    continue
                slot = sess_writes.setdefault(rel, {"edits": 0, "add": 0, "del": 0})
                slot["edits"] += int(wrec.get("editCount") or 1)
                slot["add"] += int(wrec.get("addLines") or 0)
                slot["del"] += int(wrec.get("delLines") or 0)

        if sess_up_retries > 0:
            upstream_retries += sess_up_retries
            upstream_retry_sessions += 1

        for sk_k, cnt in sess_sk_hits.items():
            skill_hit_sessions[sk_k] += 1
            skill_hit_calls[sk_k] += int(cnt)
        for m_k, cnt in sess_mcp_hits.items():
            mcp_hit_sessions[m_k] += 1
            mcp_hit_calls[m_k] += int(cnt)

        for rel_p, st in sess_writes.items():
            agg = file_churn_agg.setdefault(rel_p, {"path": scrub_sensitive_text(rel_p), "sessionCount": 0, "totalEdits": 0, "maxSessionEdits": 0, "maxSessionId": rid[:8], "totalAdditions": 0, "totalDeletions": 0})
            agg["sessionCount"] += 1
            agg["totalEdits"] += st["edits"]
            if st["edits"] > agg["maxSessionEdits"]:
                agg["maxSessionEdits"], agg["maxSessionId"] = st["edits"], rid[:8]
            agg["totalAdditions"] += st["add"]
            agg["totalDeletions"] += st["del"]

        last_ok_idx = {str(ev.get("sig") or "").strip(): idx_c for idx_c, ev in enumerate(sess_cmds) if str(ev.get("kind") or "") == "command_ok" and str(ev.get("sig") or "").strip()}
        sess_sig_fails: Dict[Tuple[str, str], Dict[str, Any]] = {}
        turn_fail_counts: Counter[int] = Counter()
        turn_last_summary: Dict[int, str] = {}

        for idx_c, ev in enumerate(sess_cmds):
            if str(ev.get("kind") or "") not in ("command_fail", "error"):
                continue
            raw_cat = str(ev.get("category") or "").strip().lower()
            if raw_cat not in ("error", "timeout", "permission", "benign"):
                raw_cat = _classify_command_diagnostic(str(ev.get("cmd") or ""), str(ev.get("stderrExcerpt") or ev.get("summary") or ""), ev.get("exitCode") if isinstance(ev.get("exitCode"), int) else None, str(ev.get("tool") or ""))
            if raw_cat == "benign":
                continue
            sig = str(ev.get("sig") or "").strip() or "unknown-error"
            t_num = int(ev.get("turn") or 1)
            cmd_txt = scrub_sensitive_text(str(ev.get("cmd") or ev.get("tool") or "").strip())[:120]
            sum_txt = scrub_sensitive_text(str(ev.get("summary") or "Command execution failed").strip())[:160]
            recovered = last_ok_idx.get(sig, -1) > idx_c
            turn_fail_counts[t_num] += 1
            turn_last_summary[t_num] = sum_txt
            rec_sf = sess_sig_fails.setdefault((sig, raw_cat), {"count": 0, "recovered": True, "cmd": cmd_txt, "summary": sum_txt, "turn": t_num})
            rec_sf["count"] += 1
            rec_sf["recovered"] = bool(rec_sf["recovered"] and recovered)
            rec_sf["cmd"] = cmd_txt or rec_sf["cmd"]
            rec_sf["summary"] = sum_txt or rec_sf["summary"]
            rec_sf["turn"] = t_num

        spin_turns_covered: Set[int] = set()
        for (sig, cat), srec in sess_sig_fails.items():
            g_agg = fail_sig_agg.setdefault((sig, cat), {"signature": scrub_sensitive_text(sig)[:120], "category": cat, "sessionCount": 0, "totalFailures": 0, "unrecoveredSessions": 0, "sampleCmd": srec["cmd"], "sampleSummary": srec["summary"]})
            g_agg["sessionCount"] += 1
            g_agg["totalFailures"] += int(srec["count"])
            g_agg["unrecoveredSessions"] += 0 if srec["recovered"] else 1
            g_agg["sampleCmd"] = g_agg["sampleCmd"] or srec["cmd"]
            if int(srec["count"]) >= 2:
                spin_turns_covered.add(int(srec["turn"]))
                spin_loops.append({"sessionId": rid[:8], "sessionTitle": sess_title, "kind": "same_command_retry", "category": cat, "failCount": int(srec["count"]), "recovered": bool(srec["recovered"]), "turnIndex": int(srec["turn"]), "cmd": srec["cmd"] or scrub_sensitive_text(sig)[:120], "summary": srec["summary"]})

        for t_num, f_cnt in turn_fail_counts.items():
            if f_cnt >= 3 and t_num not in spin_turns_covered:
                spin_loops.append({"sessionId": rid[:8], "sessionTitle": sess_title, "kind": "turn_error_burst", "category": "error", "failCount": int(f_cnt), "recovered": False, "turnIndex": int(t_num), "cmd": "multiple commands", "summary": turn_last_summary.get(t_num, "Multiple command failures in turn")})

        raw_turns = (parsed.get("rawTurns") or []) if parsed is not None else []
        total_turns += len(raw_turns) if raw_turns else (1 if int(row.get("step_count") or 0) > 0 else 0)
        for idx_t, rt in enumerate(raw_turns, start=1):
            s_ts, e_ts = rt.get("startTs"), rt.get("endTs")
            wall_dur = round(max(0.0, float(e_ts) - float(s_ts)), 1) if (s_ts is not None and e_ts is not None) else 0.0
            hw_cnt = int(rt.get("humanWaitCount") or 0)
            hw_sec = round(float(rt.get("humanWaitSec") or 0.0), 1)
            human_wait_pauses += hw_cnt
            human_wait_sec += hw_sec
            act_dur = round(float(rt["activeDurationSec"]), 1) if "activeDurationSec" in rt else max(0.0, round(wall_dur - hw_sec, 1))
            mgap = round(float(rt["maxActiveStepGapSec"]), 1) if "maxActiveStepGapSec" in rt else round(float(rt.get("maxStepGapSec") or 0.0), 1)
            tcalls, terrs = int(rt.get("toolCallCount") or 0), int(turn_fail_counts.get(idx_t, 0))
            turn_durations.append(act_dur)
            turn_tool_counts.append(float(tcalls))
            reasons = [
                *([f"active_duration={act_dur:.0f}s"] if act_dur >= 180.0 else []),
                *([f"step_gap={mgap:.0f}s"] if mgap >= 90.0 else []),
                *([f"tools={tcalls}"] if tcalls >= 20 else []),
                *([f"errors={terrs}"] if terrs >= 3 else []),
            ]
            if reasons:
                heavy_turns.append({
                    "sessionId": rid[:8], "sessionTitle": sess_title, "turnIndex": idx_t,
                    "durationSec": act_dur, "wallDurationSec": wall_dur, "maxStepGapSec": mgap,
                    "toolCallCount": tcalls, "errorCount": terrs, "reasons": reasons,
                    "promptSummary": scrub_sensitive_text(str(rt.get("userPrompt") or "").strip())[:96],
                })

    rules_preload = sum(int(r["preloadTokens"]) for r in rule_mounts)
    skills_preload = sum(int(s["preloadTokens"]) for s in skill_mounts.values())
    skills_body_total = sum(int(s["bodyTokens"]) for s in skill_mounts.values())
    mcp_preload = sum(int(m["preloadTokens"]) for m in mcp_mounts.values())
    total_preload_per_turn = rules_preload + skills_preload + mcp_preload
    eff_turns_for_tax = max(1, total_turns) if matched_sessions > 0 else 0
    zombie_confident = matched_sessions >= eff_min_zombie

    mount_usage: List[Dict[str, Any]] = []
    zombie_mounts: List[Dict[str, Any]] = []
    for entries_map, hit_sess_map, hit_call_map in ((skill_mounts, skill_hit_sessions, skill_hit_calls), (mcp_mounts, mcp_hit_sessions, mcp_hit_calls)):
        for key, ent in entries_map.items():
            s_hits, c_hits = int(hit_sess_map.get(key, 0)), int(hit_call_map.get(key, 0))
            wasted_preload = int(ent["preloadTokens"]) * eff_turns_for_tax if s_hits == 0 else 0
            rec_u = {**ent, "hitSessions": s_hits, "totalCalls": c_hits, "hitRate": round(s_hits / matched_sessions, 3) if matched_sessions > 0 else 0.0, "wastedWindowPreloadTokens": wasted_preload, "isZombie": bool(zombie_confident and s_hits == 0)}
            mount_usage.append(rec_u)
            if zombie_confident and s_hits == 0:
                zombie_mounts.append(rec_u)

    mount_usage.sort(key=lambda x: (int(x["hitSessions"]) > 0, -int(x["preloadTokens"]), -int(x["bodyTokens"]), str(x["name"]).lower()))
    zombie_mounts.sort(key=lambda x: (-int(x["wastedWindowPreloadTokens"]), -int(x["preloadTokens"]), -int(x["bodyTokens"]), str(x["name"]).lower()))
    spin_loops.sort(key=lambda x: (-int(x["failCount"]), not bool(x["recovered"]), str(x["sessionId"])))
    top_failing = sorted(fail_sig_agg.values(), key=lambda x: (-int(x["sessionCount"]), -int(x["totalFailures"]), str(x["signature"])))
    heavy_turns.sort(key=lambda x: (-float(x["durationSec"]), -int(x["toolCallCount"]), -int(x["errorCount"])))
    churn_hotspots = sorted([c for c in file_churn_agg.values() if int(c["maxSessionEdits"]) >= 3 or int(c["totalEdits"]) >= 4], key=lambda x: (-int(x["maxSessionEdits"]), -int(x["totalEdits"]), -int(x["sessionCount"]), str(x["path"])))

    denom_tok = tot_in_tok + tot_cache_tok
    recommendations: List[str] = [f"Remove duplicate skill mount '{d['name']}' (mounted in both {d['globalPath']} and {d['workspacePath']})." for d in duplicate_mounts[:3]]
    if zombie_mounts:
        z_pre, z_win = sum(int(z["preloadTokens"]) for z in zombie_mounts), sum(int(z["wastedWindowPreloadTokens"]) for z in zombie_mounts)
        preview = ", ".join(f"{z['name']} ({z['kind']})" for z in zombie_mounts[:4]) + (f" +{len(zombie_mounts) - 4} more" if len(zombie_mounts) > 4 else "")
        recommendations.append(f"Unmount or scope-restrict {len(zombie_mounts)} zero-hit mount(s) across {matched_sessions} sessions [{preview}] to save ~{z_pre} preload tokens/turn (~{z_win} tokens in window).")
    for rm in sorted(rule_mounts, key=lambda r: -int(r["preloadTokens"])):
        if int(rm["preloadTokens"]) >= 1500:
            recommendations.append(f"Trim always-on rule '{rm['path']}' ({rm['lines']} lines, ~{rm['preloadTokens']} tokens/turn): sink reference examples or enforceable checks into scripts/skills.")
    for fs in top_failing[:2]:
        if int(fs["sessionCount"]) >= 2 or int(fs["totalFailures"]) >= 3:
            recommendations.append(f"Eliminate recurring {fs['category']} failure ({fs['totalFailures']}x across {fs['sessionCount']} session(s)): `{fs['sampleCmd'] or fs['signature']}` -> codify a deterministic preflight or rule constraint.")
    for ch_f in churn_hotspots[:2]:
        if int(ch_f["maxSessionEdits"]) >= 4:
            recommendations.append(f"High single-session edit churn on `{ch_f['path']}` (up to {ch_f['maxSessionEdits']} edits in session {ch_f['maxSessionId']}, {ch_f['totalEdits']} total): check for oscillating specs or missing fast local test.")

    scope_label = "all-workspaces" if all_workspaces else (display_path(target_dir, eff_home) if target_dir is not None else "current-workspace")
    return {
        "ok": True,
        "schemaVersion": PROFILER_SCHEMA_VERSION,
        "scannedAt": now_scanned_at(),
        "scope": {"mode": "all_workspaces" if all_workspaces else "workspace", "target": scope_label, "workspaceId": str(target_ws["id"]) if target_ws is not None else "", "days": days, "limit": eff_limit, "includeBounties": bool(include_bounties), "minSessionsForZombie": eff_min_zombie, "dbConnected": bool(db_connected), "brainRootCount": len(broots)},
        "window": {
            "matchedSessions": matched_sessions, "humanSessions": human_sessions, "bountySessions": bounty_sessions, "totalTurns": total_turns, "cutoffIso": ts_to_iso(cutoff_ts) if cutoff_ts > 0 else "",
            "tokenStats": {"inputTokens": tot_in_tok, "cacheReadTokens": tot_cache_tok, "outputTokens": tot_out_tok, "cacheHitRate": round(tot_cache_tok / denom_tok, 4) if denom_tok > 0 else 0.0},
            "turnMetrics": {
                "durationSecP50": _percentile(turn_durations, 0.50),
                "durationSecP90": _percentile(turn_durations, 0.90),
                "durationSecMax": _percentile(turn_durations, 1.00),
                "toolCallsP50": _percentile(turn_tool_counts, 0.50),
                "toolCallsP90": _percentile(turn_tool_counts, 0.90),
                "toolCallsMax": int(round(_percentile(turn_tool_counts, 1.00))),
                "humanIdlePauses": human_wait_pauses,
                "humanIdleWaitSec": round(human_wait_sec, 1),
            },
            "upstreamTransportRetries": {"count": upstream_retries, "affectedSessions": upstream_retry_sessions},
        },
        "contextTax": {"rulesPreloadTokensPerTurn": rules_preload, "skillsCatalogPreloadTokensPerTurn": skills_preload, "skillsOnDemandBodyTokensTotal": skills_body_total, "mcpPreloadTokensPerTurn": mcp_preload, "totalPreloadTokensPerTurn": total_preload_per_turn, "estimatedWindowPreloadTokens": total_preload_per_turn * eff_turns_for_tax, "alwaysOnRules": rule_mounts, "duplicateMounts": duplicate_mounts, "mountedSkillsCount": len(skill_mounts), "mountedMcpCount": len(mcp_mounts), "zombieConfident": zombie_confident},
        "zombieMounts": zombie_mounts,
        "mountUsage": mount_usage,
        "spinLoops": spin_loops[:10],
        "topFailingSignatures": top_failing[:10],
        "churnHotspots": churn_hotspots[:10],
        "heavyTurns": heavy_turns[:10],
        "subagentEfficiency": {"multiAgentSessions": multi_agent_sessions, "totalChildren": total_children, "errorChildren": error_children, "zeroWriteChildren": zero_write_children, "unrecycledSwarmWorkers": unrecycled_workers},
        "recommendations": recommendations,
    }


def format_profile_report(report: Mapping[str, Any]) -> str:
    sc, win, tax = report.get("scope") or {}, report.get("window") or {}, report.get("contextTax") or {}
    tm, ts = win.get("turnMetrics") or {}, win.get("tokenStats") or {}
    up = win.get("upstreamTransportRetries") or {}
    days_v, sess_n, turns_n = float(sc.get("days") or 0), int(win.get("matchedSessions") or 0), int(win.get("totalTurns") or 0)
    lines: List[str] = [
        f"Backread Session Profile · {sc.get('target')} ({f'last {days_v:g}d' if days_v > 0 else 'all-time'})",
        f"Sessions: {sess_n} (human={win.get('humanSessions', 0)}, bounty={win.get('bountySessions', 0)}) | Turns: {turns_n} | Cache Hit: {float(ts.get('cacheHitRate') or 0.0) * 100:.1f}%",
        f"Active Turn P50/P90/Max: duration {tm.get('durationSecP50', 0)}s / {tm.get('durationSecP90', 0)}s / {tm.get('durationSecMax', 0)}s | tools {tm.get('toolCallsP50', 0)} / {tm.get('toolCallsP90', 0)} / {tm.get('toolCallsMax', 0)}",
    ]
    if int(tm.get("humanIdlePauses") or 0) > 0:
        wait_h = float(tm.get("humanIdleWaitSec") or 0.0) / 3600.0
        lines.append(f"Human/Idle Pauses (>=30m): {tm['humanIdlePauses']} gap(s) totaling {wait_h:.1f}h (excluded from active latency)")

    lines.extend([
        "",
        f"[1] Static Context Tax: ~{tax.get('totalPreloadTokensPerTurn', 0)} preload tok/turn (rules={tax.get('rulesPreloadTokensPerTurn', 0)}, skill-catalog={tax.get('skillsCatalogPreloadTokensPerTurn', 0)}, mcp={tax.get('mcpPreloadTokensPerTurn', 0)}; deferred skill bodies={tax.get('skillsOnDemandBodyTokensTotal', 0)} tok)",
    ])
    for rm in (tax.get("alwaysOnRules") or ())[:4]:
        lines.append(f"  - Rule [{rm['scope']}] {rm['name']}: {rm['lines']} lines (~{rm['preloadTokens']} tok/turn) · {rm['path']}")
    for dup in (tax.get("duplicateMounts") or ())[:3]:
        lines.append(f"  - DUP x2 Skill '{dup['name']}': global ({dup['globalPath']}) + workspace ({dup['workspacePath']})")

    zombies, min_z = list(report.get("zombieMounts") or ()), int(sc.get("minSessionsForZombie") or DEFAULT_MIN_ZOMBIE_SESSIONS)
    if zombies:
        lines.append(f"  Zombie Mounts ({len(zombies)} confirmed at 0/{sess_n} sessions, threshold>={min_z}):")
        for zm in zombies:
            src_lbl = str(zm.get("sourceHint") or zm.get("path") or "")
            lines.append(
                f"    * {zm['kind'].upper()} {zm['name']} [{zm['scope']}]: ~{zm['preloadTokens']} preload tok/turn "
                f"(~{zm['wastedWindowPreloadTokens']} tok wasted; body={zm['bodyTokens']} tok) -> {src_lbl}"
            )
    elif sess_n < min_z:
        untrig = sum(1 for m in (report.get("mountUsage") or ()) if int(m.get("hitSessions") or 0) == 0)
        lines.append(f"  Zombie check deferred: {sess_n}/{min_z} session(s) in window ({untrig}/{len(report.get('mountUsage') or ())} mounted skills/MCPs currently at 0 hits).")
    else:
        lines.append(f"  Zombie Mounts: 0 (all mounted skills/MCPs triggered at least once across {sess_n} sessions).")

    top_fails, spins = list(report.get("topFailingSignatures") or ()), list(report.get("spinLoops") or ())
    lines.extend(["", f"[2] Tool Failures & Spin Loops (recurring={len(top_fails)}, spin-loops={len(spins)})"])
    if int(up.get("count") or 0) > 0:
        lines.append(f"  - [UPSTREAM_GATEWAY] {up['count']} transient EOF/OAuth retry event(s) across {up.get('affectedSessions', 0)} session(s) (excluded from tool failures)")
    if not top_fails and not spins:
        lines.append("  - No tool execution failures recorded in window.")
    for fs in top_fails[:5]:
        lines.append(f"  - [{fs['category'].upper()}] {fs['totalFailures']}x across {fs['sessionCount']} session(s) (unrecovered={fs['unrecoveredSessions']}): {fs['sampleCmd'] or fs['signature']} -> {fs['sampleSummary']}")
    for sp in spins[:3]:
        lines.append(f"  - Spin ({sp['sessionId']} T{sp['turnIndex']}, {sp['failCount']} fails, {'recovered' if sp.get('recovered') else 'unresolved'}): {sp['cmd']} -> {sp['summary']}")

    heavy, churn = list(report.get("heavyTurns") or ()), list(report.get("churnHotspots") or ())
    lines.extend(["", f"[3] Heavy Turns & File Churn (heavy-turns={len(heavy)}, churn-files={len(churn)})"])
    if not heavy and not churn:
        lines.append("  - None exceeding thresholds in window.")
    for ht in heavy[:4]:
        lines.append(f"  - Turn {ht['sessionId']} T{ht['turnIndex']} ({', '.join(ht.get('reasons') or ())}): {ht['promptSummary'] or '(no prompt text)'}")
    for ch_f in churn[:4]:
        lines.append(f"  - Churn `{ch_f['path']}`: {ch_f['totalEdits']} edits across {ch_f['sessionCount']} session(s) (max {ch_f['maxSessionEdits']} in {ch_f['maxSessionId']}, +{ch_f['totalAdditions']}/-{ch_f['totalDeletions']})")

    sub = report.get("subagentEfficiency") or {}
    if int(sub.get("multiAgentSessions") or 0) > 0:
        lines.extend(["", f"[4] Subagent Fan-Out: {sub['multiAgentSessions']} multi-agent session(s), {sub['totalChildren']} child run(s), {sub['errorChildren']} with errors, {sub['zeroWriteChildren']} zero-write, {sub['unrecycledSwarmWorkers']} unrecycled worker(s)"])
    if recs := list(report.get("recommendations") or ()):
        lines.extend(["", "[Actionable Reductions]", *(f"  * {r}" for r in recs[:5])])
    return "\n".join(lines)
