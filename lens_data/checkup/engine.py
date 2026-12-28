"""Deterministic weekly checkup orchestrator, cold-read snapshot loader, and TOCTOU fail-closed handoff builder."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import shlex
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from ..audit import run_audit
from ..command_risk import analyze_command_risk
from ..config_scanner import scan_workspaces
from ..process_utils import get_boot_id, get_proc_cwd, get_proc_start_us, pid_is_alive
from ..profiler import profile_sessions
from ..runtime_paths import resolve_agent_lens_home
from ..schema import WorkspaceNode, display_path, safe_load_json, scrub_sensitive_text, ts_to_iso
from ..settings import LensSettings, load_settings
from .provenance import (
    DEFAULT_SUPPRESS_TTL_DAYS,
    _atomic_write_json,
    apply_provenance_reverse_lock,
    apply_suppressions_and_delta,
    collect_provenance_index,
    load_suppressions_ro,
    remove_suppression_entry,
    retire_suppression_entries,
    save_suppression_entry,
    size_to_bucket,
)
from .regressions import scan_regressions
from .scanners import (
    DEFAULT_BACKUP_COUNT_THRESHOLD,
    DEFAULT_DIR_SIZE_THRESHOLD_BYTES,
    DEFAULT_SELF_STORAGE_THRESHOLD_BYTES,
    DEFAULT_STASH_AGE_DAYS,
    _clean_git_env,
    _irreversible_digest,
    _parse_worktree_porcelain_z,
    _resolve_main_head_ref,
    _run_git_ro,
    collect_dangling_symlinks,
    inspect_cache_dir_git_disposability,
    inspect_directory_stats,
    inspect_worktree_ignored_files,
    run_cmd_headless,
    scan_multi_agent_configs,
    scan_orphan_processes,
    scan_self_storage,
    scan_static_rule_governance,
    scan_workspace_rot,
)

CHECKUP_SCHEMA_VERSION = 1
DEFAULT_OVERDUE_DAYS = 7.0
MAX_HISTORY_ENTRIES = 12
_CHECKUP_COMMIT_THREAD_LOCK = threading.RLock()


@contextlib.contextmanager
def _lock_checkup_commit(agent_lens_home: Optional[Union[str, pathlib.Path]]) -> Iterator[None]:
    """Serialize snapshot + history + suppression-retirement commits across threads and processes."""
    lock_path = resolve_agent_lens_home(agent_lens_home) / ".checkup_commit.lock"
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _CHECKUP_COMMIT_THREAD_LOCK:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

_GROUP_ORDER = (
    "config_security",
    "rules_governance",
    "workspace_rot",
    "orphan_processes",
    "self_storage",
)

_GROUP_META: Dict[str, Dict[str, str]] = {
    "config_security": {
        "titleEn": "Multi-Agent Config & Security",
        "titleZh": "多端配置与安全隐患",
        "descEn": "Credentials, hidden Unicode, unpinned MCP, risky hooks, and broad permissions.",
        "descZh": "明文凭证、隐藏 Unicode、未锁版本 MCP、高危 Hook 与过宽权限。",
    },
    "rules_governance": {
        "titleEn": "Rules & Session Evidence",
        "titleZh": "规则瘦身与会话实证",
        "descEn": "Cross-agent duplication, broken paths/Locked-by anchors, token tax, zombie mounts, and recurring failures.",
        "descZh": "跨端重复挂载、路径/守门脚本断链、常驻规则 Token 税、僵尸挂载与高频失败签名。",
    },
    "workspace_rot": {
        "titleEn": "Active Workspaces & Storage",
        "titleZh": "活跃仓腐化与大目录",
        "descEn": "Dirty repos, unpushed branches, stale stashes, worktrees, and temp/cache directories with provenance locks.",
        "descZh": "脏工作区、未推送提交、陈旧 stash、worktree 及受血缘保护锁约束的大目录。",
    },
    "orphan_processes": {
        "titleEn": "Orphan Dev & MCP Processes",
        "titleZh": "孤儿开发与 MCP 进程",
        "descEn": "Long-running detached dev/MCP/test-stub processes with TOCTOU identity fingerprints.",
        "descZh": "孤儿常驻或已删二进制的开发/MCP/测试桩进程（导出前强制复核进程指纹）。",
    },
    "self_storage": {
        "titleEn": "Backread Local Storage & Backups",
        "titleZh": "Backread 本地存储与备份",
        "descEn": "Runtime caches, ledger/archive databases, frozen replays, and backup folders.",
        "descZh": "本工具自身运行时缓存、账本/归档库、冻结回放与配置备份目录。",
    },
}


def checkup_snapshot_path(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    return resolve_agent_lens_home(agent_lens_home) / "checkup_snapshot.json"


def checkup_history_path(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    return resolve_agent_lens_home(agent_lens_home) / "checkup_history.json"


def _load_history_ro(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> List[Dict[str, Any]]:
    data = safe_load_json(checkup_history_path(agent_lens_home))
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        return []
    return [r for r in data["runs"] if isinstance(r, dict)]


def _convert_audit_findings(
    audit_findings: Sequence[Mapping[str, Any]],
    home_dir: pathlib.Path,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for af in audit_findings:
        fid = str(af.get("id") or "")
        cat = str(af.get("category") or "config_issue")
        raw_path = str(af.get("path") or "")
        disp = display_path(pathlib.Path(raw_path), home_dir) if raw_path else ""
        fixable = bool(af.get("fixable"))
        group = "rules_governance" if cat in ("skill_shadow_conflict", "work_repo_adk_drift") else "config_security"
        fstat = None
        if raw_path:
            try:
                p_obj = pathlib.Path(raw_path)
                if p_obj.is_file():
                    st = p_obj.stat()
                    fstat = {"mtimeNs": int(st.st_mtime_ns), "size": int(st.st_size)}
            except OSError:
                fstat = None
        out.append({
            "findingKey": f"audit:{fid}",
            "auditFindingId": fid,
            "group": group,
            "category": cat,
            "severity": str(af.get("severity") or "warn"),
            "riskTier": "low_risk" if fixable else "manual_decision",
            "actionKind": "whitelist_fix" if fixable else "config_review",
            "fixable": fixable,
            "fixAction": str(af.get("fixAction") or ""),
            "fixLabel": str(af.get("fixLabel") or ""),
            "fixPayload": dict(af.get("fixPayload") or {}) if isinstance(af.get("fixPayload"), dict) else {},
            "agent": "antigravity",
            "workspaceId": "",
            "title": str(af.get("title") or fid),
            "summary": scrub_sensitive_text(str(af.get("detail") or "")),
            "path": raw_path,
            "displayPath": disp,
            "line": af.get("line"),
            "suggestedAction": str(af.get("suggestedAction") or ""),
            "configHash": hashlib.sha256(f"{cat}:{disp}:{af.get('detail') or ''}".encode("utf-8")).hexdigest()[:16],
            "toctou": {"kind": "file", "path": raw_path, "fileStat": fstat} if raw_path else {"kind": "none"},
        })
    return out


def _convert_profiler_findings(profile_report: Mapping[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    findings: List[Dict[str, Any]] = []
    win = profile_report.get("window") if isinstance(profile_report.get("window"), dict) else {}
    tax = profile_report.get("contextTax") if isinstance(profile_report.get("contextTax"), dict) else {}
    zombies = list(profile_report.get("zombieMounts") or ())
    top_fails = list(profile_report.get("topFailingSignatures") or ())
    churns = list(profile_report.get("churnHotspots") or ())
    matched_sessions = int(win.get("matchedSessions") or 0)

    # 1. Always-on rule token tax summary finding if heavy
    total_preload = int(tax.get("totalPreloadTokensPerTurn") or 0)
    rules_preload = int(tax.get("rulesPreloadTokensPerTurn") or 0)
    if rules_preload >= 2000:
        findings.append({
            "findingKey": "profiler:always-on-rules-tax",
            "group": "rules_governance",
            "category": "context_token_tax",
            "severity": "warn",
            "riskTier": "manual_decision",
            "actionKind": "rule_trim",
            "agent": "multi",
            "workspaceId": "",
            "title": f"Always-on rule token tax (~{rules_preload} tok/turn)",
            "summary": f"Total static preload is ~{total_preload} tok/turn (rules={rules_preload}, skills={tax.get('skillsCatalogPreloadTokensPerTurn', 0)}, mcp={tax.get('mcpPreloadTokensPerTurn', 0)}).",
            "path": "",
            "displayPath": "global & workspace rules",
            "suggestedAction": "Trim oversized always-on rules or convert infrequent procedures to on-demand skills",
            "configHash": hashlib.sha256(f"tax:{rules_preload // 500}".encode("utf-8")).hexdigest()[:16],
            "evidence": {
                "rulesPreloadTokensPerTurn": rules_preload,
                "totalPreloadTokensPerTurn": total_preload,
                "alwaysOnRules": list(tax.get("alwaysOnRules") or ())[:6],
            },
            "toctou": {"kind": "none"},
        })

    # 2. Zero-hit zombie mounts from profiler
    for zm in zombies[:12]:
        name = str(zm.get("name") or "")
        kind = str(zm.get("kind") or "skill")
        scope = str(zm.get("scope") or "global")
        pre = int(zm.get("preloadTokens") or 0)
        wasted = int(zm.get("wastedWindowPreloadTokens") or 0)
        findings.append({
            "findingKey": f"profiler:zombie-mount:{kind}:{scope}:{name}",
            "group": "rules_governance",
            "category": "zombie_mount",
            "severity": "info",
            "riskTier": "manual_decision",
            "actionKind": "mount_prune",
            "agent": "multi",
            "workspaceId": "",
            "title": f"Zero-hit {kind} mount: {name} [{scope}]",
            "summary": f"0/{matched_sessions} sessions triggered `{name}` (~{pre} preload tok/turn, ~{wasted} wasted in window).",
            "path": str(zm.get("path") or ""),
            "displayPath": str(zm.get("sourceHint") or zm.get("path") or name),
            "suggestedAction": f"Unmount or scope-restrict `{name}` in Config if no longer needed",
            "configHash": hashlib.sha256(f"zm:{kind}:{scope}:{name}:{pre // 50}".encode("utf-8")).hexdigest()[:16],
            "evidence": {
                "kind": kind,
                "scope": scope,
                "preloadTokens": pre,
                "wastedWindowPreloadTokens": wasted,
                "matchedSessions": matched_sessions,
            },
            "toctou": {"kind": "none"},
        })

    # 3. Recurring failing command signatures -> sink into scripts/linters
    for fs in top_fails[:6]:
        sess_cnt = int(fs.get("sessionCount") or 0)
        tot_fail = int(fs.get("totalFailures") or 0)
        if sess_cnt < 2 and tot_fail < 3:
            continue
        sig = str(fs.get("signature") or "")
        sample_cmd = scrub_sensitive_text(str(fs.get("sampleCmd") or sig))[:120]
        findings.append({
            "findingKey": f"profiler:recurring-fail:{hashlib.sha256(sig.encode('utf-8')).hexdigest()[:12]}",
            "group": "rules_governance",
            "category": "recurring_failure_signature",
            "severity": "warn",
            "riskTier": "manual_decision",
            "actionKind": "sink_to_script",
            "agent": "multi",
            "workspaceId": "",
            "title": f"Recurring command failure ({tot_fail}x / {sess_cnt} sessions)",
            "summary": f"`{sample_cmd}` failed {tot_fail}x across {sess_cnt} session(s) — prose rules are not catching this.",
            "path": "",
            "displayPath": sample_cmd,
            "suggestedAction": "Codify a deterministic wrapper script, preflight check, or unit test instead of reminding models in prose",
            "configHash": hashlib.sha256(f"fail:{sig}:{tot_fail // 3}".encode("utf-8")).hexdigest()[:16],
            "evidence": {
                "category": fs.get("category"),
                "totalFailures": tot_fail,
                "sessionCount": sess_cnt,
                "unrecoveredSessions": int(fs.get("unrecoveredSessions") or 0),
                "sampleCmd": sample_cmd,
                "sampleSummary": scrub_sensitive_text(str(fs.get("sampleSummary") or ""))[:140],
            },
            "toctou": {"kind": "none"},
        })

    profiler_summary = {
        "matchedSessions": matched_sessions,
        "totalTurns": int(win.get("totalTurns") or 0),
        "rulesPreloadTokensPerTurn": rules_preload,
        "skillsCatalogPreloadTokensPerTurn": int(tax.get("skillsCatalogPreloadTokensPerTurn") or 0),
        "mcpPreloadTokensPerTurn": int(tax.get("mcpPreloadTokensPerTurn") or 0),
        "totalPreloadTokensPerTurn": total_preload,
        "zombieMountCount": len(zombies),
        "recurringFailureCount": sum(
            1 for fs in top_fails if int(fs.get("sessionCount") or 0) >= 2 or int(fs.get("totalFailures") or 0) >= 3
        ),
        "churnHotspotCount": len(churns),
        "zombieConfident": bool(tax.get("zombieConfident")),
    }
    return profiler_summary, findings


def _match_unverified_previous_keys(
    previous_keys: Optional[Mapping[str, str]],
    previous_repo_roots: Mapping[str, str],
    previous_paths: Mapping[str, str],
    current_keys: Set[str],
    scan_failures: Sequence[Mapping[str, str]],
) -> List[str]:
    """Identify previously observed keys whose absence cannot be trusted because their probe failed."""
    if not previous_keys or not scan_failures:
        return []
    unverified: List[str] = []
    for pk in sorted(previous_keys):
        if pk in current_keys:
            continue
        pk_repo = str(previous_repo_roots.get(pk) or "")
        pk_path = str(previous_paths.get(pk) or "")
        matched = False
        for fail in scan_failures:
            scope = str(fail.get("scope") or "")
            kp = str(fail.get("keyPrefix") or "")
            f_repo = str(fail.get("repoRoot") or "")
            f_disp = str(fail.get("displayPath") or "")
            if scope == "worktree_list":
                if pk.startswith("worktree:") and (not f_repo or not pk_repo or pk_repo == f_repo):
                    matched = True
                    break
            elif scope == "audit_drift" and kp:
                if pk.startswith(kp):
                    matched = True
                    break
            elif scope == "config_parse" and (f_disp or kp):
                if (f_disp and (pk_path == f_disp or f":{f_disp}:" in pk or pk.endswith(f":{f_disp}"))) or (
                    kp and (pk == kp or (kp.endswith("-") and pk.startswith(kp)))
                ):
                    matched = True
                    break
            elif kp:
                if kp.endswith((":", "/")) and pk.startswith(kp):
                    matched = True
                    break
                if pk == kp:
                    matched = True
                    break
        if matched:
            unverified.append(pk)
    return unverified


def _package_compressed_view(
    raw_findings: Sequence[Dict[str, Any]],
    suppressions: Mapping[str, Mapping[str, Any]],
    previous_keys: Optional[Mapping[str, str]],
    *,
    now_ts: float,
    scanned_at_ts: float,
    previous_scanned_at: str,
    profiler_summary: Mapping[str, Any],
    self_storage: Mapping[str, Any],
    workspace_count: int,
    regression_review: Optional[Mapping[str, Any]],
    overdue_days: float = DEFAULT_OVERDUE_DAYS,
    snapshot_wakeups: Optional[Mapping[str, Mapping[str, Any]]] = None,
    woken_events_out: Optional[Dict[str, Dict[str, Any]]] = None,
    retired_keys_out: Optional[List[str]] = None,
    unverified_previous_keys: Optional[Sequence[str]] = None,
    scan_failures: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    # Older snapshots can contain diagnostic text from tools. Treat it as
    # untrusted when showing the cause of an incomplete scan.
    failure_list = [
        {k: scrub_sensitive_text(v) if isinstance(v, str) else v for k, v in f.items()}
        for f in scan_failures if isinstance(f, Mapping)
    ]
    active, suppressed, weekly_delta = apply_suppressions_and_delta(
        raw_findings,
        suppressions,
        previous_keys,
        now_ts=now_ts,
        snapshot_wakeups=snapshot_wakeups,
        woken_events_out=woken_events_out,
        retired_keys_out=retired_keys_out,
        unverified_previous_keys=unverified_previous_keys,
        scan_failure_count=len(failure_list),
    )
    weekly_delta["previousScannedAt"] = previous_scanned_at

    # Deduplicate by findingKey deterministically
    dedup_active: Dict[str, Dict[str, Any]] = {}
    for item in active:
        k = str(item.get("findingKey") or "")
        if k and k not in dedup_active:
            dedup_active[k] = item
    active_list = list(dedup_active.values())

    low_risk_items = [f for f in active_list if f.get("riskTier") == "low_risk"]
    manual_items = [f for f in active_list if f.get("riskTier") != "low_risk"]

    low_risk_bundle = {
        "count": len(low_risk_items),
        "whitelistFixableCount": sum(1 for f in low_risk_items if f.get("fixable")),
        "handoffOnlyCount": sum(1 for f in low_risk_items if not f.get("fixable")),
        "reclaimableBytes": sum(int(f.get("sizeBytes") or 0) for f in low_risk_items),
        "items": low_risk_items,
    }

    by_group: Dict[str, List[Dict[str, Any]]] = {g: [] for g in _GROUP_ORDER}
    for item in manual_items:
        g = str(item.get("group") or "config_security")
        by_group.setdefault(g, []).append(item)

    decision_groups: List[Dict[str, Any]] = []
    for g in _GROUP_ORDER:
        items = by_group.get(g) or []
        meta = _GROUP_META[g]
        decision_groups.append({
            "id": g,
            "titleEn": meta["titleEn"],
            "titleZh": meta["titleZh"],
            "descEn": meta["descEn"],
            "descZh": meta["descZh"],
            "count": len(items),
            "highCount": sum(1 for x in items if x.get("severity") == "high"),
            "lockedCount": sum(1 for x in items if (x.get("provenance") or {}).get("reverseLocked")),
            "reclaimableBytes": sum(int(x.get("sizeBytes") or 0) for x in items),
            "items": items,
        })

    age_days = max(0.0, (now_ts - scanned_at_ts) / 86400.0) if scanned_at_ts > 0 else None
    stale = True if age_days is None else (age_days >= overdue_days)

    return {
        "ok": True,
        "schemaVersion": CHECKUP_SCHEMA_VERSION,
        "hasSnapshot": True,
        "scannedAt": ts_to_iso(scanned_at_ts),
        "scannedAtTs": scanned_at_ts,
        "ageDays": round(age_days, 2) if age_days is not None else None,
        "overdueDaysThreshold": overdue_days,
        "overdue": stale,
        "workspaceCount": workspace_count,
        "regressionReview": regression_review,
        "summary": {
            "totalActiveCount": len(active_list),
            "lowRiskCount": len(low_risk_items),
            "manualDecisionCount": len(manual_items),
            "highSeverityCount": sum(1 for f in active_list if f.get("severity") == "high"),
            "reverseLockedCount": sum(1 for f in active_list if (f.get("provenance") or {}).get("reverseLocked")),
            "suppressedCount": len(suppressed),
            "scanFailureCount": len(failure_list),
            "scanIncomplete": bool(weekly_delta.get("scanIncomplete")),
        },
        "scanFailures": failure_list,
        "weeklyDelta": weekly_delta,
        "lowRiskBundle": low_risk_bundle,
        "decisionGroups": decision_groups,
        "suppressedFindings": suppressed,
        "profilerSummary": dict(profiler_summary),
        "selfStorage": dict(self_storage),
    }


def run_checkup(
    *,
    home_dir: Optional[pathlib.Path] = None,
    code_root: Optional[pathlib.Path] = None,
    global_agents_dir: Optional[pathlib.Path] = None,
    gemini_dir: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[Union[str, pathlib.Path]] = None,
    workspaces: Optional[Sequence[WorkspaceNode]] = None,
    settings: Optional[LensSettings] = None,
    days: float = 14.0,
    save: bool = True,
    now_ts: Optional[float] = None,
    dir_size_threshold_bytes: int = DEFAULT_DIR_SIZE_THRESHOLD_BYTES,
    stash_age_days: float = DEFAULT_STASH_AGE_DAYS,
    self_storage_threshold_bytes: int = DEFAULT_SELF_STORAGE_THRESHOLD_BYTES,
    backup_count_threshold: int = DEFAULT_BACKUP_COUNT_THRESHOLD,
    process_probe: Optional[Callable[[], Sequence[Mapping[str, Any]]]] = None,
    boot_id_override: Optional[str] = None,
    proc_start_us_fn: Optional[Callable[[int], Optional[int]]] = None,
    proc_exe_path_fn: Optional[Callable[[int], Optional[str]]] = None,
    proc_cwd_fn: Optional[Callable[[int], Optional[str]]] = None,
    ledger_db_override: Optional[pathlib.Path] = None,
    extra_session_mtimes: Optional[Mapping[str, float]] = None,
    external_session_limit: Optional[int] = None,
    skip_profiler: bool = False,
) -> Dict[str, Any]:
    """Run full deterministic local checkup (zero LLM, zero network) and optionally persist snapshot."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    eff_home = (home_dir or pathlib.Path.home()).expanduser()
    cfg = settings or load_settings(home_dir=eff_home, cli_overrides={"code_root": code_root} if code_root is not None else None)
    eff_code = cfg.code_root
    eff_gagents = (global_agents_dir or (eff_home / ".agents")).expanduser()
    eff_gdir = (gemini_dir or (eff_home / ".gemini")).expanduser()
    eff_lens_home = resolve_agent_lens_home(agent_lens_home)
    ws_list = list(workspaces) if workspaces is not None else scan_workspaces(eff_home, eff_code, eff_gdir, settings=cfg)

    # 1. Existing config audit findings
    all_raw: List[Dict[str, Any]] = []
    scan_failures: List[Dict[str, str]] = []
    audit_raw = run_audit(
        home_dir=eff_home,
        code_root=eff_code,
        global_agents_dir=eff_gagents,
        gemini_dir=eff_gdir,
        workspaces=ws_list,
        settings=cfg,
        scan_failures=scan_failures,
    )
    all_raw.extend(_convert_audit_findings(audit_raw, eff_home))

    # 2. Multi-agent configs (Claude / Codex / Antigravity / Pi): MCP, secrets, hidden Unicode, hooks, perms
    all_raw.extend(
        scan_multi_agent_configs(
            eff_home,
            eff_gdir,
            eff_gagents,
            ws_list,
            settings=cfg,
            scan_failures=scan_failures,
        )
    )

    # 3. Static rule governance (cross-agent duplication, backtick path & Locked-by drift, bloat)
    all_raw.extend(scan_static_rule_governance(eff_home, eff_gdir, eff_gagents, ws_list))

    # 4. Runtime session evidence (reuse profiler.py)
    if skip_profiler:
        profiler_summary = {
            "matchedSessions": 0,
            "totalTurns": 0,
            "rulesPreloadTokensPerTurn": 0,
            "skillsCatalogPreloadTokensPerTurn": 0,
            "mcpPreloadTokensPerTurn": 0,
            "totalPreloadTokensPerTurn": 0,
            "zombieMountCount": 0,
            "recurringFailureCount": 0,
            "churnHotspotCount": 0,
            "zombieConfident": False,
        }
    else:
        prof = profile_sessions(
            all_workspaces=True,
            days=float(days),
            home_dir=eff_home,
            code_root=eff_code,
            global_agents_dir=eff_gagents,
            gemini_dir=eff_gdir,
            now_ts=eff_now,
        )
        profiler_summary, prof_findings = _convert_profiler_findings(prof)
        all_raw.extend(prof_findings)

    # 5. Active workspace rot (dirty, unpushed, stale stash, worktrees, large temp/cache dirs)
    all_raw.extend(
        scan_workspace_rot(
            eff_home,
            eff_code,
            ws_list,
            now_ts=eff_now,
            dir_size_threshold_bytes=dir_size_threshold_bytes,
            stash_age_days=stash_age_days,
            scan_failures=scan_failures,
        )
    )

    regression_review = scan_regressions(eff_home, ws_list)

    # 6. Orphan dev/MCP processes
    all_raw.extend(
        scan_orphan_processes(
            home_dir=eff_home,
            workspaces=ws_list,
            process_probe=process_probe,
            boot_id_override=boot_id_override,
            proc_start_us_fn=proc_start_us_fn,
            proc_exe_path_fn=proc_exe_path_fn,
            proc_cwd_fn=proc_cwd_fn,
            scan_failures=scan_failures,
        )
    )

    # 7. Backread own local storage & backups
    self_storage, self_findings = scan_self_storage(
        eff_home,
        eff_lens_home,
        cfg.backup_root,
        size_threshold_bytes=self_storage_threshold_bytes,
        backup_count_threshold=backup_count_threshold,
    )
    all_raw.extend(self_findings)

    # 8. Include discovered linked worktrees and orphan-process repos in session matching
    prov_workspaces: List[WorkspaceNode] = list(ws_list)
    seen_prov_ws = {os.path.realpath(str(w.get("fullPath") or "")) for w in prov_workspaces if w.get("fullPath")}
    home_real_str = os.path.realpath(str(eff_home)).rstrip(os.sep)
    for idx_wt, item in enumerate(all_raw):
        cat_item = item.get("category")
        if cat_item == "zombie_worktree" and item.get("path"):
            wt_real = os.path.realpath(str(item["path"])).rstrip(os.sep)
            if wt_real and wt_real not in seen_prov_ws:
                seen_prov_ws.add(wt_real)
                prov_workspaces.append({
                    "id": f"wt-prov-{idx_wt}",
                    "label": pathlib.Path(wt_real).name,
                    "relPath": pathlib.Path(wt_real).name,
                    "fullPath": wt_real,
                })
        elif cat_item == "orphan_process":
            for cand_key in ("repoRoot", "cwd"):
                cand_val = str(item.get(cand_key) or "").strip()
                if not cand_val or not cand_val.startswith("/"):
                    continue
                cand_real = os.path.realpath(cand_val).rstrip(os.sep)
                if not cand_real or cand_real in ("", home_real_str) or cand_real in seen_prov_ws:
                    continue
                if os.path.isdir(cand_real):
                    seen_prov_ws.add(cand_real)
                    prov_workspaces.append({
                        "id": f"proc-prov-{idx_wt}",
                        "label": pathlib.Path(cand_real).name,
                        "relPath": pathlib.Path(cand_real).name,
                        "fullPath": cand_real,
                    })

    # Provenance reverse protection lock + coarse state fingerprints (using real read-only session associations)
    prov_kwargs: Dict[str, Any] = {
        "now_ts": eff_now,
        "code_root": eff_code,
        "global_agents_dir": eff_gagents,
        "gemini_dir": eff_gdir,
        "ledger_db_override": ledger_db_override,
        "extra_session_mtimes": extra_session_mtimes,
    }
    if external_session_limit is not None:
        prov_kwargs["external_session_limit"] = int(external_session_limit)
    prov_index = collect_provenance_index(
        eff_home,
        eff_lens_home,
        prov_workspaces,
        **prov_kwargs,
    )
    enriched = [apply_provenance_reverse_lock(f, prov_index, now_ts=eff_now) for f in all_raw]
    # Deterministic sort across runs
    enriched.sort(key=lambda x: (str(x.get("group") or ""), str(x.get("riskTier") or ""), str(x.get("findingKey") or "")))

    # 9. Load prior history & suppressions, compute weekly delta, and (when saving) commit atomically under lock
    def _build_and_maybe_commit() -> Dict[str, Any]:
        if save:
            existing_snap = safe_load_json(checkup_snapshot_path(eff_lens_home))
            existing_ts = float(existing_snap.get("scannedAtTs") or 0.0) if isinstance(existing_snap, dict) else 0.0
            if existing_ts > eff_now:
                return load_checkup_view(eff_lens_home, now_ts=existing_ts)

        history = _load_history_ro(eff_lens_home)
        prev_run = history[-1] if history else None
        previous_keys = prev_run.get("findingFingerprints") if isinstance(prev_run, dict) and isinstance(prev_run.get("findingFingerprints"), dict) else None
        previous_repo_roots = prev_run.get("findingRepoRoots") if isinstance(prev_run, dict) and isinstance(prev_run.get("findingRepoRoots"), dict) else {}
        previous_paths = prev_run.get("findingPaths") if isinstance(prev_run, dict) and isinstance(prev_run.get("findingPaths"), dict) else {}
        previous_scanned_at = str(prev_run.get("scannedAt") or "") if isinstance(prev_run, dict) else ""
        suppressions = load_suppressions_ro(eff_lens_home)
        current_key_set = {str(f.get("findingKey") or "") for f in enriched if f.get("findingKey")}
        unverified_prev_keys = _match_unverified_previous_keys(
            previous_keys,
            previous_repo_roots,
            previous_paths,
            current_key_set,
            scan_failures,
        )
        woken_events: Dict[str, Dict[str, Any]] = {}
        retired_keys: List[str] = []

        view = _package_compressed_view(
            enriched,
            suppressions,
            previous_keys,
            now_ts=eff_now,
            scanned_at_ts=eff_now,
            previous_scanned_at=previous_scanned_at,
            profiler_summary=profiler_summary,
            self_storage=self_storage,
            workspace_count=len(ws_list),
            regression_review=regression_review,
            woken_events_out=woken_events,
            retired_keys_out=retired_keys,
            unverified_previous_keys=unverified_prev_keys,
            scan_failures=scan_failures,
        )

        if save:
            raw_snapshot = {
                "schemaVersion": CHECKUP_SCHEMA_VERSION,
                "scannedAt": ts_to_iso(eff_now),
                "scannedAtTs": eff_now,
                "workspaceCount": len(ws_list),
                "regressionReview": regression_review,
                "scanContext": {
                    "homeDir": str(eff_home),
                    "codeRoot": str(eff_code),
                    "globalAgentsDir": str(eff_gagents),
                    "geminiDir": str(eff_gdir),
                    "ledgerDbOverride": str(ledger_db_override) if ledger_db_override else "",
                    "workspaces": [
                        {"id": str(w.get("id") or ""), "label": str(w.get("label") or ""), "fullPath": str(w.get("fullPath") or "")}
                        for w in prov_workspaces
                        if w.get("fullPath")
                    ],
                },
                "previousScannedAt": previous_scanned_at,
                "previousKeys": previous_keys,
                "unverifiedPreviousKeys": unverified_prev_keys,
                "scanFailures": scan_failures,
                "wokenEvents": woken_events,
                "profilerSummary": profiler_summary,
                "selfStorage": self_storage,
                "findings": enriched,
            }
            _atomic_write_json(checkup_snapshot_path(eff_lens_home), raw_snapshot)

            # Consume expired / state-changed suppression wakeups so subsequent scans classify them as persisting
            if retired_keys:
                retire_suppression_entries(eff_lens_home, retired_keys, expected_records=suppressions)

            # Append compact history entry (fingerprints only, never raw secrets).
            # Preserve unverified prior keys whose scan probe failed so failed scans never erase baseline issues.
            next_fps = {str(f["findingKey"]): str(f["stateFingerprint"]) for f in enriched}
            next_repo_roots = {
                str(f["findingKey"]): str(f.get("repoRoot") or "")
                for f in enriched
                if f.get("findingKey") and f.get("repoRoot")
            }
            next_paths = {
                str(f["findingKey"]): str(f.get("displayPath") or "")
                for f in enriched
                if f.get("findingKey") and f.get("displayPath")
            }
            if previous_keys:
                for upk in unverified_prev_keys:
                    if upk not in next_fps and upk in previous_keys:
                        next_fps[upk] = str(previous_keys[upk])
                        if upk in previous_repo_roots:
                            next_repo_roots[upk] = str(previous_repo_roots[upk])
                        if upk in previous_paths:
                            next_paths[upk] = str(previous_paths[upk])
            next_history = list(history)
            next_history.append({
                "scannedAt": ts_to_iso(eff_now),
                "scannedAtTs": eff_now,
                "findingFingerprints": next_fps,
                "findingRepoRoots": next_repo_roots,
                "findingPaths": next_paths,
                "totalActiveCount": view["summary"]["totalActiveCount"],
            })
            _atomic_write_json(
                checkup_history_path(eff_lens_home),
                {"schemaVersion": 1, "runs": next_history[-MAX_HISTORY_ENTRIES:]},
            )
        return view

    if save:
        with _lock_checkup_commit(eff_lens_home):
            return _build_and_maybe_commit()
    return _build_and_maybe_commit()


def load_checkup_view(
    agent_lens_home: Optional[Union[str, pathlib.Path]] = None,
    *,
    now_ts: Optional[float] = None,
    overdue_days: float = DEFAULT_OVERDUE_DAYS,
) -> Dict[str, Any]:
    """Cold read ONLY of persisted checkup snapshot + suppression overlay. Never scans or creates files."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    snap = safe_load_json(checkup_snapshot_path(agent_lens_home))
    if not isinstance(snap, dict) or not isinstance(snap.get("findings"), list):
        return {
            "ok": True,
            "schemaVersion": CHECKUP_SCHEMA_VERSION,
            "hasSnapshot": False,
            "scannedAt": "",
            "scannedAtTs": 0.0,
            "ageDays": None,
            "overdueDaysThreshold": overdue_days,
            "overdue": True,
            "workspaceCount": 0,
            "summary": {
                "totalActiveCount": 0,
                "lowRiskCount": 0,
                "manualDecisionCount": 0,
                "highSeverityCount": 0,
                "reverseLockedCount": 0,
                "suppressedCount": 0,
                "scanFailureCount": 0,
                "scanIncomplete": False,
            },
            "scanFailures": [],
            "weeklyDelta": {
                "hasPrevious": False,
                "previousScannedAt": "",
                "newCount": 0,
                "wokenCount": 0,
                "persistingCount": 0,
                "resolvedCount": 0,
                "unverifiedCount": 0,
                "scanFailureCount": 0,
                "scanIncomplete": False,
                "suppressedCount": 0,
            },
            "lowRiskBundle": {
                "count": 0,
                "whitelistFixableCount": 0,
                "handoffOnlyCount": 0,
                "reclaimableBytes": 0,
                "items": [],
            },
            "decisionGroups": [
                {
                    "id": g,
                    "titleEn": _GROUP_META[g]["titleEn"],
                    "titleZh": _GROUP_META[g]["titleZh"],
                    "descEn": _GROUP_META[g]["descEn"],
                    "descZh": _GROUP_META[g]["descZh"],
                    "count": 0,
                    "highCount": 0,
                    "lockedCount": 0,
                    "reclaimableBytes": 0,
                    "items": [],
                }
                for g in _GROUP_ORDER
            ],
            "suppressedFindings": [],
            "profilerSummary": {
                "matchedSessions": 0,
                "totalTurns": 0,
                "rulesPreloadTokensPerTurn": 0,
                "skillsCatalogPreloadTokensPerTurn": 0,
                "mcpPreloadTokensPerTurn": 0,
                "totalPreloadTokensPerTurn": 0,
                "zombieMountCount": 0,
                "recurringFailureCount": 0,
                "churnHotspotCount": 0,
                "zombieConfident": False,
            },
            "selfStorage": {"totalBytes": 0, "locations": []},
        }

    suppressions = load_suppressions_ro(agent_lens_home)
    raw_findings = [f for f in snap.get("findings") or () if isinstance(f, dict)]
    prev_keys = snap.get("previousKeys") if isinstance(snap.get("previousKeys"), dict) else None
    snap_wakeups = snap.get("wokenEvents") if isinstance(snap.get("wokenEvents"), dict) else None
    snap_unverified = [str(k) for k in (snap.get("unverifiedPreviousKeys") or ()) if str(k)]
    snap_failures = [f for f in (snap.get("scanFailures") or ()) if isinstance(f, dict)]
    return _package_compressed_view(
        raw_findings,
        suppressions,
        prev_keys,
        now_ts=eff_now,
        scanned_at_ts=float(snap.get("scannedAtTs") or 0.0),
        previous_scanned_at=str(snap.get("previousScannedAt") or ""),
        profiler_summary=snap.get("profilerSummary") if isinstance(snap.get("profilerSummary"), dict) else {},
        self_storage=snap.get("selfStorage") if isinstance(snap.get("selfStorage"), dict) else {"totalBytes": 0, "locations": []},
        regression_review=snap.get("regressionReview"),
        workspace_count=int(snap.get("workspaceCount") or 0),
        overdue_days=overdue_days,
        snapshot_wakeups=snap_wakeups,
        unverified_previous_keys=snap_unverified,
        scan_failures=snap_failures,
    )


def suppress_checkup_finding(
    agent_lens_home: Optional[Union[str, pathlib.Path]],
    *,
    finding_key: str,
    reason: str = "",
    ttl_days: float = DEFAULT_SUPPRESS_TTL_DAYS,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    snap = safe_load_json(checkup_snapshot_path(agent_lens_home))
    if not isinstance(snap, dict) or not isinstance(snap.get("findings"), list):
        return {"ok": False, "error": "no_checkup_snapshot", "message": "No persisted checkup snapshot found."}
    match = next((f for f in snap["findings"] if isinstance(f, dict) and f.get("findingKey") == finding_key), None)
    if match is None:
        return {"ok": False, "error": "finding_not_found", "message": f"Finding key not found in snapshot: {finding_key}"}
    rec = save_suppression_entry(
        agent_lens_home,
        finding_key=finding_key,
        state_fingerprint=str(match.get("stateFingerprint") or ""),
        state_buckets=match.get("stateBuckets") or {},
        reason=reason,
        ttl_days=ttl_days,
        now_ts=now_ts,
    )
    view = load_checkup_view(agent_lens_home, now_ts=now_ts)
    return {"ok": True, "suppression": rec, "checkup": view}


def unsuppress_checkup_finding(
    agent_lens_home: Optional[Union[str, pathlib.Path]],
    *,
    finding_key: str,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    removed = remove_suppression_entry(agent_lens_home, finding_key=finding_key)
    view = load_checkup_view(agent_lens_home, now_ts=now_ts)
    return {"ok": True, "removed": removed, "checkup": view}


def _live_proc_cmd(pid: int) -> Optional[str]:
    rc, out, _, err = run_cmd_headless(["ps", "-o", "command=", "-p", str(pid)], timeout=2.0)
    if err or rc != 0:
        return None
    s = out.decode("utf-8", errors="replace").strip()
    return s or None


def _verify_toctou_target(
    finding: Mapping[str, Any],
    *,
    now_ts: Optional[float] = None,
    live_proc_cmd_fn: Optional[Callable[[int], Optional[str]]] = None,
    boot_id_override: Optional[str] = None,
    proc_start_us_fn: Optional[Callable[[int], Optional[int]]] = None,
    pid_alive_fn: Optional[Callable[[int], bool]] = None,
    proc_cwd_fn: Optional[Callable[[int], Optional[str]]] = None,
) -> Tuple[bool, str, str]:
    """Fail-closed live TOCTOU check. Returns (ok, error_code, detail)."""
    toctou = finding.get("toctou") if isinstance(finding.get("toctou"), dict) else {}
    kind = str(toctou.get("kind") or "none")

    if kind == "process":
        pid = int(toctou.get("pid") or 0)
        exp_boot = str(toctou.get("bootId") or "")
        exp_start = int(toctou.get("startUs") or 0)
        exp_hash = str(toctou.get("cmdHash") or "")
        exp_cwd = str(toctou.get("cwd") or "").strip()
        assoc_verified = bool(toctou.get("associationVerified", finding.get("processAssociationVerified", False)))
        live_boot = boot_id_override or get_boot_id()
        if exp_boot and live_boot != exp_boot:
            return False, "toctou_boot_changed", f"Host rebooted since snapshot (expected boot {exp_boot[:8]}, got {live_boot[:8]})."
        alive_fn = pid_alive_fn or pid_is_alive
        if pid <= 0 or not alive_fn(pid):
            return False, "toctou_process_gone", f"PID {pid} is no longer running."
        start_fn = proc_start_us_fn or get_proc_start_us
        live_start = start_fn(pid)
        if exp_start <= 0 or live_start is None or int(live_start) != exp_start:
            return False, "toctou_pid_reused", f"PID {pid} start timestamp mismatch (snapshot={exp_start}, live={live_start}); possible PID reuse."
        cmd_fn = live_proc_cmd_fn or _live_proc_cmd
        live_cmd = cmd_fn(pid)
        if not live_cmd:
            return False, "toctou_process_changed", f"Unable to verify live command line for PID {pid}."
        live_hash = "sha256:" + hashlib.sha256(scrub_sensitive_text(live_cmd).encode("utf-8", errors="replace")).hexdigest()[:16]
        if exp_hash and live_hash != exp_hash:
            return False, "toctou_process_changed", f"PID {pid} command line changed since snapshot."
        if not assoc_verified or not exp_cwd:
            return (
                False,
                "toctou_process_cwd_unverified",
                f"Cannot establish authoritative working directory / workspace association for PID {pid}; refusing kill command.",
            )
        cwd_fn = proc_cwd_fn or get_proc_cwd
        live_cwd = (cwd_fn(pid) or "").strip()
        if not live_cwd:
            return (
                False,
                "toctou_process_cwd_unverified",
                f"Cannot verify live working directory for PID {pid}; refusing kill command.",
            )
        exp_cwd_clean = exp_cwd[:-10].strip() if exp_cwd.endswith(" (deleted)") else exp_cwd
        live_cwd_clean = live_cwd[:-10].strip() if live_cwd.endswith(" (deleted)") else live_cwd
        if os.path.realpath(live_cwd_clean).rstrip(os.sep) != os.path.realpath(exp_cwd_clean).rstrip(os.sep):
            return False, "toctou_process_changed", f"PID {pid} working directory changed since snapshot."
        return True, "", ""

    if kind == "dangling_symlinks":
        raw_p = str(toctou.get("path") or "")
        p_obj = pathlib.Path(raw_p)
        if not raw_p or not p_obj.is_dir():
            return False, "toctou_path_missing", f"Directory no longer exists: {finding.get('displayPath') or raw_p}"
        live_broken = collect_dangling_symlinks(p_obj)
        exp_count = int(toctou.get("brokenCount") or 0)
        exp_digest = str(toctou.get("brokenDigest") or "")
        live_digest = _irreversible_digest("|".join(live_broken))
        if len(live_broken) != exp_count or (exp_digest and live_digest != exp_digest):
            return (
                False,
                "toctou_symlinks_changed",
                f"Dangling symlink inventory changed since snapshot ({exp_count} -> {len(live_broken)}).",
            )
        return True, "", ""

    if kind in ("directory", "worktree"):
        raw_p = str(toctou.get("path") or "")
        p_obj = pathlib.Path(raw_p)
        if not raw_p or not p_obj.is_dir():
            return False, "toctou_path_missing", f"Directory no longer exists: {finding.get('displayPath') or raw_p}"

        if kind == "worktree":
            exp_clean = bool(toctou.get("isClean"))
            exp_merged = bool(toctou.get("isMerged"))
            exp_sha = str(toctou.get("headSha") or "")
            repo_root = str(toctou.get("repoRoot") or finding.get("repoRoot") or "")

            # Re-verify live worktree registration, lock state, cleanliness, HEAD, and ancestry against live integration ref
            if repo_root:
                raw_wt_list, err_wt_list = _run_git_ro(repo_root, ["worktree", "list", "--porcelain", "-z"])
                if err_wt_list or raw_wt_list is None:
                    return False, "toctou_worktree_changed", f"Cannot verify worktree registration: {err_wt_list}"
                wt_entries = _parse_worktree_porcelain_z(raw_wt_list)
                raw_real = os.path.realpath(raw_p)
                live_wt_entry = next((e for e in wt_entries if os.path.realpath(str(e.get("worktreePath") or "")) == raw_real), None)
                if live_wt_entry is None:
                    return False, "toctou_worktree_changed", "Worktree is no longer registered in the parent repository."
                if live_wt_entry.get("locked"):
                    return False, "toctou_worktree_changed", "Worktree is locked in git; refusing removal."

            raw_st, err_st = _run_git_ro(raw_p, ["status", "--porcelain", "-uall", "-z"])
            if err_st:
                return False, "toctou_worktree_changed", f"Cannot verify worktree git status: {err_st}"
            live_clean = raw_st == b""
            if exp_clean and not live_clean:
                return False, "toctou_worktree_changed", "Worktree acquired uncommitted changes since snapshot."
            raw_hd, err_hd = _run_git_ro(raw_p, ["rev-parse", "HEAD"])
            live_sha = raw_hd.decode("utf-8", errors="replace").strip() if (not err_hd and raw_hd) else ""
            if exp_sha and live_sha != exp_sha:
                return False, "toctou_worktree_changed", f"Worktree HEAD changed since snapshot ({exp_sha[:8]} -> {live_sha[:8]})."
            if exp_merged:
                if not repo_root or not live_sha:
                    return False, "toctou_worktree_changed", "Cannot re-verify worktree merge ancestry."
                live_main_head = _resolve_main_head_ref(repo_root)
                if not live_main_head:
                    return False, "toctou_worktree_changed", "Cannot resolve current integration branch to verify merge status."
                rc_m, _, _, err_m = run_cmd_headless(
                    ["git", "-c", "core.fsmonitor=false", "--no-optional-locks", "-C", repo_root, "merge-base", "--is-ancestor", live_sha, live_main_head],
                    env=_clean_git_env(),
                    timeout=3.0,
                )
                if err_m or rc_m != 0:
                    return False, "toctou_worktree_changed", "Worktree commit is no longer an ancestor of the integration branch."
            live_ign = inspect_worktree_ignored_files(raw_p)
            if live_ign.get("incomplete"):
                return False, "toctou_scan_incomplete", "Unable to inspect git-ignored files inside worktree."
            exp_ign_sufs = sorted({str(x) for x in (toctou.get("nonCacheSuffixes") or ())})
            live_ign_sufs = sorted(live_ign.get("nonCacheSuffixes") or ())
            if live_ign_sufs != exp_ign_sufs:
                return (
                    False,
                    "toctou_worktree_changed",
                    f"Worktree ignored non-cache files changed since snapshot ({exp_ign_sufs} -> {live_ign_sufs}).",
                )

        excl_names = tuple(str(x) for x in (toctou.get("excludeNames") or ()) if str(x))
        excl_prefs = tuple(str(x) for x in (toctou.get("excludePrefixes") or ()) if str(x))
        live_stats = inspect_directory_stats(p_obj, exclude_names=excl_names, exclude_prefixes=excl_prefs)
        if live_stats.get("incomplete"):
            return (
                False,
                "toctou_scan_incomplete",
                "Live directory verification was incomplete (truncated or unreadable entries); refusing destructive action.",
            )
        exp_mtime = float(toctou.get("latestMtime") or 0.0)
        exp_count = int(toctou.get("fileCount") or 0)
        exp_non_cache = sorted({str(x) for x in (toctou.get("nonCacheSuffixes") or ())})
        exp_size_bucket = str(toctou.get("sizeBucket") or "")
        exp_inv_digest = str(toctou.get("inventoryDigest") or "")
        live_size_bucket = size_to_bucket(int(live_stats["bytes"]))

        if abs(live_stats["latestMtime"] - exp_mtime) > 1e-6:
            return False, "toctou_dir_modified", f"Directory modified after snapshot (live latest mtime {live_stats['latestMtimeIso']})."
        if int(live_stats["fileCount"]) != exp_count:
            return False, "toctou_dir_modified", f"File count changed since snapshot ({exp_count} -> {live_stats['fileCount']})."
        if kind != "worktree" and sorted(live_stats["nonCacheSuffixes"]) != exp_non_cache:
            return False, "toctou_dir_modified", f"Non-cache file suffixes changed since snapshot ({exp_non_cache} -> {live_stats['nonCacheSuffixes']})."
        if exp_size_bucket and live_size_bucket != exp_size_bucket:
            return False, "toctou_dir_modified", f"Size bucket changed since snapshot ({exp_size_bucket} -> {live_size_bucket})."
        if exp_inv_digest and str(live_stats.get("inventoryDigest") or "") != exp_inv_digest:
            return False, "toctou_dir_modified", "Directory per-entry inventory fingerprint changed since snapshot."
        if kind == "directory" and finding.get("category") == "large_temp_or_cache_dir":
            snap_git_own = finding.get("gitOwnership") if isinstance(finding.get("gitOwnership"), dict) else {}
            if finding.get("riskTier") == "low_risk" or bool(snap_git_own.get("disposable")):
                repo_root = str(toctou.get("repoRoot") or finding.get("repoRoot") or "")
                outer_repo_root = str(toctou.get("outerRepoRoot") or finding.get("outerRepoRoot") or "")
                live_git_own = inspect_cache_dir_git_disposability(
                    p_obj,
                    repo_root=repo_root,
                    outer_repo_root=outer_repo_root,
                )
                if live_git_own.get("incomplete") or not live_git_own.get("disposable"):
                    return (
                        False,
                        "toctou_dir_git_not_disposable",
                        "Directory contains tracked, locally edited, or unignored files in git (or git check failed); refusing removal.",
                    )
        return True, "", ""

    if kind == "git_repo":
        raw_p = str(toctou.get("path") or "")
        check = str(toctou.get("check") or "")
        if not raw_p or not pathlib.Path(raw_p).is_dir():
            return False, "toctou_path_missing", f"Git repository no longer exists: {finding.get('displayPath') or raw_p}"
        if check == "dirty":
            raw_st, err_st = _run_git_ro(raw_p, ["status", "--porcelain", "-uall", "-z"])
            if err_st or raw_st is None:
                return False, "toctou_git_repo_changed", f"Cannot verify git status: {err_st}"
            live_entries = [x for x in raw_st.split(b"\x00") if x]
            live_digest = _irreversible_digest(raw_st.decode("utf-8", errors="replace"))
            exp_cnt = int(toctou.get("dirtyCount") or 0)
            exp_dig = str(toctou.get("dirtyDigest") or "")
            if len(live_entries) != exp_cnt or (exp_dig and live_digest != exp_dig):
                return False, "toctou_git_repo_changed", f"Working tree dirty state changed since snapshot ({exp_cnt} -> {len(live_entries)})."
            return True, "", ""
        if check == "unpushed":
            raw_up, err_up = _run_git_ro(
                raw_p,
                ["for-each-ref", "--format=%(refname:short)\t%(upstream:short)\t%(upstream:track)", "refs/heads"],
            )
            if err_up or raw_up is None:
                return False, "toctou_git_repo_changed", f"Cannot verify unpushed branches: {err_up}"
            live_ahead = sorted(
                f"{parts[0]} {parts[2]}"
                for ln in raw_up.decode("utf-8", errors="replace").splitlines()
                if len(parts := ln.split("\t")) >= 3 and "ahead " in parts[2]
            )
            exp_ahead = sorted(str(x) for x in (toctou.get("branches") or ()))
            if live_ahead != exp_ahead:
                return False, "toctou_git_repo_changed", f"Unpushed branch state changed since snapshot ({exp_ahead} -> {live_ahead})."
            return True, "", ""
        if check == "stale_stash":
            raw_stash, err_stash = _run_git_ro(raw_p, ["stash", "list", "--format=%gd\t%ct\t%gs"])
            if err_stash or raw_stash is None:
                return False, "toctou_git_repo_changed", f"Cannot verify git stashes: {err_stash}"
            age_days = float(toctou.get("stashAgeDays") or DEFAULT_STASH_AGE_DAYS)
            eff_now_t = float(now_ts) if now_ts is not None else time.time()
            cutoff = eff_now_t - (age_days * 86400.0)
            live_refs = [
                parts[0]
                for ln in raw_stash.decode("utf-8", errors="replace").splitlines()
                if len(parts := ln.split("\t", 2)) >= 2 and parts[1].isdigit() and float(parts[1]) < cutoff
            ]
            exp_refs = [str(x) for x in (toctou.get("stashRefs") or ())]
            if live_refs != exp_refs:
                return False, "toctou_git_repo_changed", f"Stale stash list changed since snapshot ({len(exp_refs)} -> {len(live_refs)})."
            return True, "", ""
        return False, "toctou_git_repo_changed", "Unsupported or unverified git_repo TOCTOU check."

    if kind == "file":
        raw_p = str(toctou.get("path") or "")
        exp_stat = toctou.get("fileStat") if isinstance(toctou.get("fileStat"), dict) else None
        if raw_p and exp_stat is not None:
            p_obj = pathlib.Path(raw_p)
            try:
                st = p_obj.stat()
            except OSError:
                return False, "toctou_file_missing", f"File no longer exists: {finding.get('displayPath') or raw_p}"
            if int(st.st_mtime_ns) != int(exp_stat.get("mtimeNs") or 0) or int(st.st_size) != int(exp_stat.get("size") or 0):
                return False, "toctou_file_modified", f"File modified since snapshot: {finding.get('displayPath') or raw_p}"
        return True, "", ""

    return True, "", ""


_DESTRUCTIVE_ACTION_KINDS = frozenset({
    "process_kill",
    "worktree_remove",
    "cache_clean",
    "symlink_cleanup",
})


def _suggested_command_for_verified(finding: Mapping[str, Any]) -> str:
    """Build explicit manual-review command ONLY for TOCTOU-verified, unlocked items."""
    prov = finding.get("provenance") if isinstance(finding.get("provenance"), dict) else {}
    if prov.get("reverseLocked") or prov.get("provenanceIncomplete"):
        return ""
    action = str(finding.get("actionKind") or "")
    raw_path = str(finding.get("path") or "")
    if action == "process_kill":
        pid = int(((finding.get("toctou") or {}).get("pid")) or 0)
        return f"kill {pid}" if pid > 0 else ""
    if action == "worktree_remove" and raw_path and finding.get("riskTier") == "low_risk":
        repo_root = str(finding.get("repoRoot") or (finding.get("worktreeMeta") or {}).get("repoRoot") or "")
        if repo_root:
            return f"git -C {shlex.quote(repo_root)} worktree remove {shlex.quote(raw_path)}"
    if action == "cache_clean" and raw_path and finding.get("riskTier") == "low_risk":
        return f"rm -rf {shlex.quote(raw_path)}"
    if action == "symlink_cleanup" and raw_path and finding.get("riskTier") == "low_risk":
        return f"find {shlex.quote(raw_path)} -type l ! -exec test -e {{}} \\; -delete"
    return ""


def verify_and_build_handoff(
    agent_lens_home: Optional[Union[str, pathlib.Path]],
    finding_keys: Sequence[str],
    *,
    now_ts: Optional[float] = None,
    live_proc_cmd_fn: Optional[Callable[[int], Optional[str]]] = None,
    boot_id_override: Optional[str] = None,
    proc_start_us_fn: Optional[Callable[[int], Optional[int]]] = None,
    pid_alive_fn: Optional[Callable[[int], bool]] = None,
    proc_cwd_fn: Optional[Callable[[int], Optional[str]]] = None,
    ledger_db_override: Optional[pathlib.Path] = None,
    extra_session_mtimes: Optional[Mapping[str, float]] = None,
    external_session_limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Fail-closed live TOCTOU + active-work provenance re-verification before exporting Decision Handoff.

    Any drifted directory, modified file, dirty worktree, reused PID, incomplete scan,
    or newly opened Matter/Goal/session protection is blocked and strictly excluded
    from destructive command output.
    """
    eff_now = float(now_ts) if now_ts is not None else time.time()
    snap = safe_load_json(checkup_snapshot_path(agent_lens_home))
    if not isinstance(snap, dict) or not isinstance(snap.get("findings"), list):
        return {
            "ok": False,
            "error": "no_checkup_snapshot",
            "message": "No persisted checkup snapshot found. Run `backread checkup` first.",
        }
    by_key = {str(f.get("findingKey") or ""): f for f in snap["findings"] if isinstance(f, dict) and f.get("findingKey")}
    ordered_keys = list(dict.fromkeys(str(k).strip() for k in finding_keys if str(k).strip()))
    if not ordered_keys:
        return {
            "ok": False,
            "error": "no_findings_selected",
            "message": "Select at least one finding to build a Decision Handoff.",
        }

    # Refresh live active-work protection index (matters, goal contracts, sessions)
    scan_ctx = snap.get("scanContext") if isinstance(snap.get("scanContext"), dict) else {}
    ctx_home = pathlib.Path(str(scan_ctx.get("homeDir") or pathlib.Path.home())).expanduser()
    ctx_code = pathlib.Path(str(scan_ctx.get("codeRoot") or (ctx_home / "code"))).expanduser()
    ctx_gagents = pathlib.Path(str(scan_ctx.get("globalAgentsDir") or (ctx_home / ".agents"))).expanduser()
    ctx_gdir = pathlib.Path(str(scan_ctx.get("geminiDir") or (ctx_home / ".gemini"))).expanduser()
    ctx_ledger_raw = str(scan_ctx.get("ledgerDbOverride") or "").strip()
    eff_ledger_db = ledger_db_override or (pathlib.Path(ctx_ledger_raw) if ctx_ledger_raw else None)
    ctx_workspaces = [w for w in (scan_ctx.get("workspaces") or ()) if isinstance(w, dict) and w.get("fullPath")]
    live_prov_kwargs: Dict[str, Any] = {
        "now_ts": eff_now,
        "code_root": ctx_code,
        "global_agents_dir": ctx_gagents,
        "gemini_dir": ctx_gdir,
        "ledger_db_override": eff_ledger_db,
        "extra_session_mtimes": extra_session_mtimes,
    }
    if external_session_limit is not None:
        live_prov_kwargs["external_session_limit"] = int(external_session_limit)
    live_prov_index = collect_provenance_index(
        ctx_home,
        agent_lens_home,
        ctx_workspaces,
        **live_prov_kwargs,
    )

    verified_items: List[Dict[str, Any]] = []
    blocked_items: List[Dict[str, Any]] = []

    for fk in ordered_keys:
        item = by_key.get(fk)
        if item is None:
            blocked_items.append({
                "findingKey": fk,
                "title": fk,
                "code": "toctou_not_in_snapshot",
                "reason": "Finding key is not present in the latest persisted snapshot.",
            })
            continue
        ok, err_code, err_detail = _verify_toctou_target(
            item,
            now_ts=eff_now,
            live_proc_cmd_fn=live_proc_cmd_fn,
            boot_id_override=boot_id_override,
            proc_start_us_fn=proc_start_us_fn,
            pid_alive_fn=pid_alive_fn,
            proc_cwd_fn=proc_cwd_fn,
        )
        if not ok:
            blocked_items.append({
                "findingKey": fk,
                "title": str(item.get("title") or fk),
                "displayPath": str(item.get("displayPath") or ""),
                "code": err_code,
                "reason": err_detail,
            })
            continue

        # Live active-work provenance recheck: block destructive actions whenever live reverse lock
        # or incomplete provenance is set (whether newly acquired OR already protected at snapshot time!).
        # Never promote a snapshot manual_decision item into low_risk during handoff — require a fresh scan.
        refreshed = apply_provenance_reverse_lock(item, live_prov_index, now_ts=eff_now)
        snap_locked = bool((item.get("provenance") or {}).get("reverseLocked"))
        live_prov = refreshed.get("provenance") or {}
        live_locked = bool(live_prov.get("reverseLocked"))
        live_prov_incomplete = bool(live_prov.get("provenanceIncomplete"))
        snap_was_low_risk = item.get("riskTier") == "low_risk"
        if not snap_was_low_risk and refreshed.get("riskTier") == "low_risk":
            refreshed["riskTier"] = "manual_decision"
        live_demoted = snap_was_low_risk and refreshed.get("riskTier") != "low_risk"
        is_destructive_action = str(item.get("actionKind") or "") in _DESTRUCTIVE_ACTION_KINDS

        if live_prov_incomplete and is_destructive_action:
            reasons = "; ".join(live_prov.get("lockReasons") or ()) or "Provenance source unreadable"
            blocked_items.append({
                "findingKey": fk,
                "title": str(item.get("title") or fk),
                "displayPath": str(item.get("displayPath") or ""),
                "code": "toctou_provenance_unreadable",
                "reason": f"Cannot verify active-work protection before destructive command: {reasons}",
            })
            continue

        if (live_locked and is_destructive_action) or (not snap_locked and live_locked) or live_demoted:
            reasons = "; ".join(live_prov.get("lockReasons") or ()) or "Active work protection detected"
            blocked_items.append({
                "findingKey": fk,
                "title": str(item.get("title") or fk),
                "displayPath": str(item.get("displayPath") or ""),
                "code": "toctou_provenance_protected",
                "reason": f"Protected by reverse lock; refusing destructive handoff: {reasons}",
            })
            continue

        cmd = _suggested_command_for_verified(refreshed)
        risk = analyze_command_risk(cmd) if cmd else None
        verified_items.append({
            "findingKey": fk,
            "group": str(refreshed.get("group") or ""),
            "category": str(refreshed.get("category") or ""),
            "riskTier": str(refreshed.get("riskTier") or "manual_decision"),
            "title": str(refreshed.get("title") or fk),
            "displayPath": str(refreshed.get("displayPath") or ""),
            "suggestedAction": str(refreshed.get("suggestedAction") or ""),
            "command": cmd,
            "commandRisk": risk,
            "provenance": live_prov,
        })

    # Render clean, scrubbed Markdown handoff (ZERO destructive commands for blocked items!)
    md_lines: List[str] = [
        "# Backread Weekly Checkup Decision Handoff",
        f"- Snapshot: `{snap.get('scannedAt') or ''}`",
        f"- Verified at: `{ts_to_iso(eff_now)}` (verified={len(verified_items)}, blocked={len(blocked_items)})",
        "",
    ]
    if blocked_items:
        md_lines.append("## Blocked by TOCTOU Verification (Re-run `backread checkup` before acting)")
        for b in blocked_items:
            md_lines.append(f"- [BLOCKED:{b['code']}] {b['title']} — {b['reason']}")
        md_lines.append("")

    if verified_items:
        md_lines.append("## Verified Decisions")
        for idx, v in enumerate(verified_items, start=1):
            prov = v.get("provenance") or {}
            lock_note = f" [PROTECTED: {'; '.join(prov.get('lockReasons') or ())}]" if prov.get("reverseLocked") else ""
            md_lines.append(f"{idx}. **{v['title']}** (`{v['displayPath'] or v['findingKey']}`){lock_note}")
            if v["suggestedAction"]:
                md_lines.append(f"   - Action: {v['suggestedAction']}")
            if v["command"]:
                r_lvl = str((v.get("commandRisk") or {}).get("highestRisk") or "unknown")
                md_lines.append(f"   - Command (risk={r_lvl}): `{v['command']}`")
        md_lines.append("")

    handoff_md = scrub_sensitive_text("\n".join(md_lines).strip() + "\n")
    return {
        "ok": True,
        "generatedAt": ts_to_iso(eff_now),
        "snapshotScannedAt": str(snap.get("scannedAt") or ""),
        "verifiedCount": len(verified_items),
        "blockedCount": len(blocked_items),
        "hasBlocked": len(blocked_items) > 0,
        "verifiedItems": verified_items,
        "blockedItems": blocked_items,
        "handoffMarkdown": handoff_md,
    }
